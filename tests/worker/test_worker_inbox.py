"""Giriş klasörü: eşleme dosyası, tarama, sahiplenme ve taşıma (veritabanı yok)."""

import os
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from cribrum.config import Settings, load_worker_settings
from cribrum.ingest.split import is_link
from cribrum.worker.inbox import (
    DONE,
    ERROR_SUFFIX,
    FAILED,
    FILE_LOCK_SUFFIX,
    PROCESSING,
    FileClaim,
    Inbox,
    LinkedPathError,
    Notice,
    claim_attempts,
    load_source_map,
)

SOURCES = {"app": "synthetic-app_log", "efatura": "github:furkankadioglu/efatura"}
OLD = time.time() - 3600


def _inbox(root: Path, **kwargs) -> Inbox:
    kwargs.setdefault("settle_seconds", 5)
    inbox = Inbox(root, SOURCES, worker="w-1-abc", **kwargs)
    inbox.prepare()
    return inbox


def _drop(path: Path, text: str = '{"a": 1}\n', *, age: float | None = 3600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if age is not None:
        moment = time.time() - age
        os.utime(path, (moment, moment))
    return path


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --- eşleme dosyası ---------------------------------------------------------------------


def test_packaged_map_has_the_efatura_source():
    assert load_source_map() == {"efatura": "github:furkankadioglu/efatura"}


def test_map_from_a_file(tmp_path):
    path = tmp_path / "map.toml"
    path.write_text('[sources]\napp = " synthetic-app_log "\n"b-2.x" = "s:a/b"\n', "utf-8")
    assert load_source_map(path) == {"app": "synthetic-app_log", "b-2.x": "s:a/b"}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "non-empty [sources]"),
        ("[sources]\n", "non-empty [sources]"),
        ('[sources]\na = "x"\n[other]\nb = 1\n', "non-empty [sources]"),
        ('[sources]\n"a:b" = "x"\n', "folder name"),
        ('[sources]\n"a/b" = "x"\n', "folder name"),
        ('[sources]\n_done = "x"\n', "folder name"),
        ('[sources]\n".x" = "x"\n', "folder name"),
        ('[sources]\nApp = "x"\napp = "y"\n', "differ only in case"),
        ("[sources]\napp = 3\n", "must be text"),
        ('[sources]\napp = "  "\n', "source id"),
        ('[sources]\napp = "' + "x" * 201 + '"\n', "source id"),
        ("[sources\n", "invalid inbox source map"),
    ],
)
def test_invalid_map_is_rejected(tmp_path, text, message):
    path = tmp_path / "map.toml"
    path.write_text(text, "utf-8")
    with pytest.raises(ValueError, match=message.replace("[", r"\[")):
        load_source_map(path)


def test_missing_map_is_reported(tmp_path):
    with pytest.raises(ValueError, match="not found"):
        load_source_map(tmp_path / "yok.toml")


# --- ayarlar ------------------------------------------------------------------------------


DEV = Settings(env="dev", data_dir=Path("data"), database_url="postgresql:///x_dev")
PROD = Settings(env="prod", data_dir=Path("/app/data"), database_url="postgresql:///x_prod")


def test_worker_settings_defaults():
    settings = load_worker_settings(DEV, {})
    assert settings.inbox_dir == Path("data") / "raw" / "inbox" / "dev"
    assert settings.sources_file is None
    assert (settings.poll_seconds, settings.settle_seconds) == (5.0, 5.0)
    # Kullanıcının onayladığı sınırlar: 20 MB, 50 000 kayıt; toplam metin 100 M karakter.
    assert (settings.max_file_bytes, settings.max_records, settings.max_text_chars) == (
        20 * 1024 * 1024,
        50_000,
        100 * 1024 * 1024,
    )
    # Dev ve prod aynı klasörü paylaşmaz.
    assert load_worker_settings(PROD, {}).inbox_dir == Path("/app/data/raw/inbox/prod")


def test_worker_settings_from_environment():
    settings = load_worker_settings(
        DEV,
        {
            "CRIBRUM_INBOX_DIR": " /in ",
            "CRIBRUM_INBOX_SOURCES": "/m.toml",
            "CRIBRUM_WORKER_POLL_SECONDS": "0.5",
            "CRIBRUM_INBOX_SETTLE_SECONDS": "0",
            "CRIBRUM_INBOX_MAX_FILE_MB": "0.5",
            "CRIBRUM_INBOX_MAX_RECORDS": " 1000 ",
            "CRIBRUM_INBOX_MAX_TEXT_MB": "2",
        },
    )
    assert settings.inbox_dir == Path("/in")
    assert settings.sources_file == Path("/m.toml")
    assert (settings.poll_seconds, settings.settle_seconds) == (0.5, 0.0)
    assert (settings.max_file_bytes, settings.max_records, settings.max_text_chars) == (
        512 * 1024,
        1000,
        2 * 1024 * 1024,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CRIBRUM_INBOX_DIR", " "),
        ("CRIBRUM_INBOX_SOURCES", ""),
        ("CRIBRUM_WORKER_POLL_SECONDS", "0"),
        ("CRIBRUM_WORKER_POLL_SECONDS", "nan"),
        ("CRIBRUM_WORKER_POLL_SECONDS", "inf"),
        ("CRIBRUM_WORKER_POLL_SECONDS", "beş"),
        ("CRIBRUM_INBOX_SETTLE_SECONDS", "-1"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "0"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "-3"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "nan"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "inf"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "2000"),
        ("CRIBRUM_INBOX_MAX_FILE_MB", "yirmi"),
        ("CRIBRUM_INBOX_MAX_RECORDS", "0"),
        ("CRIBRUM_INBOX_MAX_RECORDS", "1.5"),
        ("CRIBRUM_INBOX_MAX_RECORDS", ""),
        ("CRIBRUM_INBOX_MAX_RECORDS", "20000000"),
        ("CRIBRUM_INBOX_MAX_TEXT_MB", "0.0000001"),
    ],
)
def test_invalid_worker_settings_are_rejected(name, value):
    with pytest.raises(ValueError, match=name):
        load_worker_settings(DEV, {name: value})


# --- tarama -------------------------------------------------------------------------------


def test_prepare_creates_worker_and_source_folders(tmp_path):
    root = tmp_path / "inbox"
    _inbox(root)
    assert sorted(p.name for p in root.iterdir()) == sorted(
        [PROCESSING, DONE, FAILED, "app", "efatura"]
    )


def test_scan_takes_settled_files_oldest_first(tmp_path):
    inbox = _inbox(tmp_path)
    newer = _drop(tmp_path / "app" / "a.jsonl", age=100)
    older = _drop(tmp_path / "efatura" / "z.jsonl", age=200)
    _drop(tmp_path / "app" / "fresh.jsonl", age=None)

    scan = inbox.scan()

    assert [c.path for c in scan.ready] == [older, newer]
    assert [c.source_id for c in scan.ready] == [
        "github:furkankadioglu/efatura",
        "synthetic-app_log",
    ]
    assert scan.unsettled == 1
    assert scan.notices == []


@pytest.mark.parametrize(
    "name",
    [
        ".hidden.jsonl",
        "~$lock.csv",
        "a.jsonl~",
        "a.jsonl.tmp",
        "a.PART",
        "b.crdownload",
        "desktop.ini",
        "Thumbs.db",
    ],
)
def test_temporary_and_hidden_files_are_skipped_quietly(tmp_path, name):
    inbox = _inbox(tmp_path)
    _drop(tmp_path / "app" / name)
    scan = inbox.scan()
    assert (scan.ready, scan.unsettled, scan.notices) == ([], 0, [])


def test_unmapped_folder_and_root_file_stay_and_are_reported_once(tmp_path):
    inbox = _inbox(tmp_path)
    unmapped = _drop(tmp_path / "bilinmeyen" / "a.jsonl")
    loose = _drop(tmp_path / "kok.jsonl")
    _drop(tmp_path / "app" / "alt" / "b.jsonl")

    first = inbox.scan()
    second = inbox.scan()

    assert first.ready == []
    messages = " | ".join(n.message for n in first.notices)
    assert "bilinmeyen/ has no source mapping; its 1 entry(ies) stay in place" in messages
    assert "kok.jsonl is in the inbox root and stays in place" in messages
    assert "app/alt is not a regular file" in messages
    assert len(first.notices) == 3
    assert second.notices == []
    assert unmapped.exists() and loose.exists()

    # Sorun kaybolup yeniden belirirse yeniden uyarılır.
    loose.rename(tmp_path / "app" / "kok.jsonl")
    inbox.scan()
    _drop(tmp_path / "kok.jsonl")
    assert [n.key for n in inbox.scan().notices] == ["root:kok.jsonl"]


def test_empty_unmapped_folder_is_not_reported(tmp_path):
    inbox = _inbox(tmp_path)
    (tmp_path / "bos").mkdir()
    assert inbox.scan().notices == []


# --- sahiplenme ve taşıma ------------------------------------------------------------------


def _claim(inbox: Inbox, path: Path) -> FileClaim:
    [candidate] = [c for c in inbox.scan().ready if c.path == path]
    claim = inbox.claim(candidate)
    assert claim is not None
    return claim


def test_claim_moves_the_file_with_its_name(tmp_path):
    inbox = _inbox(tmp_path)
    path = _drop(tmp_path / "app" / "forms.csv", "a,b\n1,2\n")

    claim = _claim(inbox, path)

    assert not path.exists()
    assert claim.path.name == "forms.csv"
    assert claim.path.read_text("utf-8") == "a,b\n1,2\n"
    assert claim.dir.parent == tmp_path / PROCESSING / "app"
    assert claim.dir.name.startswith("w-1-abc.")
    assert (claim.folder, claim.source_id, claim.shown) == (
        "app",
        "synthetic-app_log",
        "app/forms.csv",
    )
    assert inbox.scan().ready == []


def test_second_claim_of_the_same_file_loses(tmp_path):
    first = _inbox(tmp_path)
    second = Inbox(tmp_path, SOURCES, worker="w-2-def", settle_seconds=5)
    path = _drop(tmp_path / "app" / "a.jsonl")
    [candidate] = first.scan().ready

    assert first.claim(candidate) is not None
    assert second.claim(candidate) is None
    # Kaybedenin boş sahiplenme klasörü kalmaz.
    assert len(list((tmp_path / PROCESSING / "app").iterdir())) == 1
    assert not path.exists()


def test_concurrent_claims_take_each_file_exactly_once(tmp_path):
    """Windows'ta yalnız yeniden adlandırmayla iki iş parçacığı aynı dosyayı alabiliyordu."""
    inboxes = [_inbox(tmp_path)] + [
        Inbox(tmp_path, SOURCES, worker=f"w-{n}-zzz", settle_seconds=5) for n in range(2, 5)
    ]
    for number in range(150):
        _drop(tmp_path / "app" / f"{number:03}.jsonl", f"{number}\n")
    candidates = inboxes[0].scan().ready
    taken: list[list[FileClaim]] = [[] for _ in inboxes]
    start = threading.Barrier(len(inboxes))

    def run(index: int) -> None:
        start.wait()
        for candidate in candidates:
            claim = inboxes[index].claim(candidate)
            if claim is not None:
                taken[index].append(claim)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(inboxes))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    claims = [claim for group in taken for claim in group]
    assert sorted(c.name for c in claims) == [f"{n:03}.jsonl" for n in range(150)]
    assert all(c.path.read_text("utf-8") == f"{int(c.name[:3])}\n" for c in claims)
    assert list((tmp_path / "app").iterdir()) == []
    # Kilit dosyası kalmaz.
    assert [p.name for p in (tmp_path / PROCESSING / "app").iterdir() if p.is_file()] == []


def test_claim_lock_held_by_another_worker(tmp_path, caplog):
    inbox = _inbox(tmp_path)
    path = _drop(tmp_path / "app" / "a.jsonl")
    [candidate] = inbox.scan().ready
    lock = tmp_path / PROCESSING / "app" / f"a.jsonl{FILE_LOCK_SUFFIX}"
    lock.parent.mkdir()
    lock.write_text("", "utf-8")

    assert inbox.claim(candidate) is None
    assert path.exists() and lock.exists()

    # Ölen işçinin kilidi bir süre sonra kalkar; sonraki deneme alır.
    os.utime(lock, (OLD, OLD))
    assert inbox.claim(candidate) is None
    assert not lock.exists()
    assert "removed a stale claim lock" in caplog.text
    assert inbox.claim(candidate) is not None


def test_done_keeps_the_name_and_never_overwrites(tmp_path):
    inbox = _inbox(tmp_path)
    first = inbox.done(_claim(inbox, _drop(tmp_path / "app" / "a.jsonl", "bir\n")))
    second = inbox.done(_claim(inbox, _drop(tmp_path / "app" / "a.jsonl", "iki\n")))

    assert first == tmp_path / DONE / "app" / "a.jsonl"
    assert first.read_text("utf-8") == "bir\n"
    assert second.name == "a.jsonl" and second.parent.parent == tmp_path / DONE / "app"
    assert second.read_text("utf-8") == "iki\n"
    assert list((tmp_path / PROCESSING / "app").iterdir()) == []


def test_fail_writes_the_reason_next_to_the_file(tmp_path):
    inbox = _inbox(tmp_path)
    claim = _claim(inbox, _drop(tmp_path / "efatura" / "x.txt", "gizli içerik\n"))

    moved = inbox.fail(claim, "unsupported file type\n(supported: .json)")

    assert moved == tmp_path / FAILED / "efatura" / "x.txt"
    note = (tmp_path / FAILED / "efatura" / f"x.txt{ERROR_SUFFIX}").read_text("utf-8")
    assert "file: efatura/x.txt\n" in note
    assert "source_id: github:furkankadioglu/efatura\n" in note
    assert "reason: unsupported file type (supported: .json)\n" in note
    assert "gizli" not in note

    again = inbox.fail(_claim(inbox, _drop(tmp_path / "efatura" / "x.txt", "2\n")), "r2")
    assert again.parent.parent == tmp_path / FAILED / "efatura"
    assert again.read_text("utf-8") == "2\n"
    assert "reason: r2" in (again.parent / f"x.txt{ERROR_SUFFIX}").read_text("utf-8")
    # İlk dosya ve notu değişmedi.
    assert moved.read_text("utf-8") == "gizli içerik\n"
    assert "unsupported" in (tmp_path / FAILED / "efatura" / f"x.txt{ERROR_SUFFIX}").read_text(
        "utf-8"
    )


def test_release_puts_the_file_back(tmp_path):
    inbox = _inbox(tmp_path)
    path = _drop(tmp_path / "app" / "a.jsonl")
    claim = _claim(inbox, path)

    assert inbox.release(claim) == path
    assert path.exists()
    assert list((tmp_path / PROCESSING / "app").iterdir()) == []


def test_release_with_a_new_file_of_the_same_name_leaves_a_stale_claim(tmp_path):
    inbox = _inbox(tmp_path, file_lease=timedelta(minutes=30))
    path = _drop(tmp_path / "app" / "a.jsonl", "eski\n")
    claim = _claim(inbox, path)
    _drop(path, "yeni\n")

    assert inbox.release(claim) == claim.path
    assert path.read_text("utf-8") == "yeni\n"
    assert claim.path.read_text("utf-8") == "eski\n"
    assert inbox.stale_claims() == [claim.dir]


def test_stale_claim_is_taken_over(tmp_path):
    dead = _inbox(tmp_path, file_lease=timedelta(minutes=30))
    claim = _claim(dead, _drop(tmp_path / "app" / "a.jsonl"))
    alive = Inbox(tmp_path, SOURCES, worker="w-2-def", settle_seconds=5)

    assert alive.stale_claims() == []
    os.utime(claim.dir, (OLD, OLD))
    [stale] = alive.stale_claims()

    taken = alive.reclaim(stale)
    assert isinstance(taken, FileClaim)
    assert taken.dir.name.startswith("w-2-def.")
    assert (taken.folder, taken.source_id, taken.name) == ("app", "synthetic-app_log", "a.jsonl")
    assert alive.stale_claims() == []
    # İkinci alan kaybeder.
    assert dead.reclaim(stale) is None


def test_odd_stale_claims(tmp_path):
    inbox = _inbox(tmp_path, file_lease=timedelta(seconds=1))
    empty = tmp_path / PROCESSING / "app" / "w-9-x.1"
    empty.mkdir(parents=True)
    double = tmp_path / PROCESSING / "app" / "w-9-x.2"
    double.mkdir()
    _drop(double / "a.jsonl")
    _drop(double / "b.jsonl")
    for path in (empty, double):
        os.utime(path, (OLD, OLD))

    results = [inbox.reclaim(path) for path in inbox.stale_claims()]

    assert results[0] is None
    assert not empty.exists()
    assert isinstance(results[1], Notice)
    assert "does not hold exactly one regular file" in results[1].message
    assert len(_files(tmp_path / PROCESSING)) == 2


def test_worker_name_must_be_a_folder_name(tmp_path):
    with pytest.raises(ValueError, match="worker name"):
        Inbox(tmp_path, SOURCES, worker="a/b", settle_seconds=0)


# --- deneme sayısı ---------------------------------------------------------------------


def test_attempts_are_counted_in_the_claim_folder_name(tmp_path):
    inbox = _inbox(tmp_path)
    claim = _claim(inbox, _drop(tmp_path / "app" / "a.jsonl"))
    assert claim.attempts == 1 and claim.dir.name.endswith(".t1")

    # Ertelenen dosya hemen yeniden alınabilir; her alma bir deneme.
    assert inbox.postpone(claim) == claim.path
    for expected in (2, 3, 4):
        [stale] = inbox.stale_claims()
        taken = inbox.reclaim(stale)
        assert isinstance(taken, FileClaim)
        assert taken.attempts == expected and taken.dir.name.endswith(f".t{expected}")
        inbox.postpone(taken)


@pytest.mark.parametrize(
    ("name", "attempts"),
    [("w-1-abc.0123456789ab.t1", 1), ("w-1.abc.t17", 17), ("w-99-dead.000000000000", 1)],
)
def test_claim_attempts_from_the_folder_name(name, attempts):
    assert claim_attempts(name) == attempts


def test_release_resets_the_count(tmp_path):
    inbox = _inbox(tmp_path)
    path = _drop(tmp_path / "app" / "a.jsonl")
    claim = _claim(inbox, path)
    inbox.postpone(claim)
    [stale] = inbox.stale_claims()
    taken = inbox.reclaim(stale)
    assert taken.attempts == 2

    inbox.release(taken)
    assert _claim(inbox, path).attempts == 1


# --- garip dosya adları -----------------------------------------------------------------

ODD = "fatura‮gpj.jsonl"  # sağdan sola yazım işareti: adı görünüşte değiştirir


def test_odd_file_names_are_escaped_in_the_log_and_the_note(tmp_path):
    inbox = _inbox(tmp_path)
    claim = _claim(inbox, _drop(tmp_path / "app" / ODD))

    assert claim.shown == "app/fatura\\u202egpj.jsonl"
    moved = inbox.fail(claim, "bozuk‮\x1b[31m")
    note = (moved.parent / f"{ODD}{ERROR_SUFFIX}").read_text("utf-8")
    assert "file: app/fatura\\u202egpj.jsonl\n" in note
    assert "reason: bozuk\\u202e\\x1b[31m\n" in note
    assert "‮" not in note and "\x1b" not in note


# --- bağlantılar (sembolik bağlantı, Windows junction) ----------------------------------


def _dir_link(target: Path, link: Path) -> None:
    """Klasör bağlantısı: Windows'ta junction (yetki gerekmez), POSIX'te sembolik bağlantı."""
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_junction_is_seen_as_a_link(tmp_path):
    link = tmp_path / "bag"
    _dir_link(tmp_path / "hedef", link)
    assert is_link(os.lstat(link))


def test_inbox_root_that_is_a_link_is_refused(tmp_path):
    root = tmp_path / "inbox"
    _dir_link(tmp_path / "baska", root)
    inbox = Inbox(root, SOURCES, worker="w-1-abc", settle_seconds=0)

    with pytest.raises(LinkedPathError, match="link or junction"):
        inbox.prepare()
    with pytest.raises(LinkedPathError):
        inbox.scan()
    with pytest.raises(LinkedPathError):
        inbox.stale_claims()
    assert list((tmp_path / "baska").iterdir()) == []


def test_source_folder_that_is_a_link_is_not_read(tmp_path):
    outside = tmp_path / "disari"
    secret = _drop(outside / "gizli.jsonl")
    root = tmp_path / "inbox"
    root.mkdir()
    _dir_link(outside, root / "app")
    inbox = _inbox(root)

    scan = inbox.scan()

    assert scan.ready == []
    assert [n.key for n in scan.notices] == ["link:app"]
    assert "is a link or junction; links are not followed" in scan.notices[0].message
    assert secret.exists()


@pytest.mark.parametrize("folder", [PROCESSING, DONE, FAILED])
def test_worker_folder_that_is_a_link_is_refused(tmp_path, folder):
    root = tmp_path / "inbox"
    root.mkdir()
    _dir_link(tmp_path / "disari", root / folder)

    with pytest.raises(LinkedPathError, match=folder):
        Inbox(root, SOURCES, worker="w-1-abc", settle_seconds=0).prepare()
    assert list((tmp_path / "disari").iterdir()) == []


def test_links_under_the_worker_folders_are_refused_and_nothing_moves(tmp_path):
    inbox = _inbox(tmp_path / "inbox")
    root = inbox.root
    outside = tmp_path / "disari"
    _dir_link(outside / "p", root / PROCESSING / "app")
    path = _drop(root / "app" / "a.jsonl")
    [candidate] = inbox.scan().ready

    with pytest.raises(LinkedPathError, match="_processing/app"):
        inbox.claim(candidate)
    assert path.exists()

    _dir_link(outside / "d", root / DONE / "efatura")
    _dir_link(outside / "f", root / FAILED / "efatura")
    claim = _claim(inbox, _drop(root / "efatura" / "b.jsonl"))
    with pytest.raises(LinkedPathError, match="_done/efatura"):
        inbox.done(claim)
    with pytest.raises(LinkedPathError, match="_failed/efatura"):
        inbox.fail(claim, "x")
    assert claim.path.exists()
    assert _files(outside) == []


def test_linked_claim_folder_is_not_taken_over(tmp_path):
    inbox = _inbox(tmp_path / "inbox", file_lease=timedelta(seconds=1))
    _drop(tmp_path / "disari" / "a.jsonl")
    link = inbox.root / PROCESSING / "app" / "w-9-x.1"
    link.parent.mkdir()
    _dir_link(tmp_path / "disari", link)

    assert inbox.stale_claims(now=time.time() + 3600) == []


def test_file_links_in_a_source_folder_are_not_read(tmp_path):
    inbox = _inbox(tmp_path / "inbox")
    target = _drop(tmp_path / "disari" / "gizli.jsonl")
    _dir_link(tmp_path / "disari", inbox.root / "app" / "klasor-bagi")
    try:
        os.symlink(target, inbox.root / "app" / "dosya-bagi.jsonl")
    except OSError:
        pytest.skip("symbolic links need extra rights on this system")

    scan = inbox.scan()

    assert scan.ready == []
    assert sorted(n.key for n in scan.notices) == [
        "nested:app/dosya-bagi.jsonl",
        "nested:app/klasor-bagi",
    ]
