"""CLI: özet, hata mesajları ve çıkış kodları."""

from pathlib import Path

import pytest

import cribrum.__main__ as cli
from conftest import FIXTURES
from cribrum.config import Settings
from cribrum.grouping import run as grouping_run
from cribrum.ingest import reprocess as reprocess_module
from cribrum.store import RowCounts, count_rows
from db_support import connect_test_db

APP_LOG = FIXTURES / "app_log" / "synthetic_app.jsonl"


@pytest.fixture(autouse=True)
def _dev_environment(monkeypatch):
    """Testler kabuğun ayarından bağımsızdır."""
    monkeypatch.delenv("CRIBRUM_ENV", raising=False)
    monkeypatch.delenv("CRIBRUM_DATABASE_URL", raising=False)


def _use_database(monkeypatch, url: str) -> None:
    # `load_settings` yalnız `_dev`/`_prod` kabul eder; test veritabanı doğrudan verilir.
    settings = Settings(env="dev", data_dir=Path("data"), database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_ingesting_the_same_file_twice(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    read = len([line for line in APP_LOG.read_text("utf-8").split("\n") if line.strip()])
    args = ("ingest", str(APP_LOG), "--source-id", "synthetic-app_log")

    code, out, err = _run(capsys, *args)
    first = count_rows(db)
    assert (code, err) == (0, "")
    assert f"read={read} new={first.raw_records} " in out
    assert f"signals={first.signals} quarantined={first.quarantine}" in out

    code, out, err = _run(capsys, *args)
    assert (code, err) == (0, "")
    assert f"read={read} new=0 duplicate={read} signals=0 quarantined=0" in out
    assert count_rows(db) == first


def test_quarantine_reason_is_shown_without_record_content(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    path = tmp_path / "q.jsonl"
    path.write_text(
        '{"ts": "gizli-zaman", "level": "error", "service": "s", "message": "gizli-mesaj"}\n',
        encoding="utf-8",
    )

    code, out, err = _run(capsys, "ingest", str(path), "--source-id", "s")

    assert (code, err) == (3, "")
    assert "quarantined=1" in out
    assert "grouping: signals=0 incidents=0" in out
    assert "quarantined line 1: parse_error (adapter: app_log, raw_id: " in out
    assert "gizli" not in out + err


def test_failed_file_is_reported_and_the_others_are_loaded(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    broken = tmp_path / "broken.jsonl"
    broken.write_bytes(b'{"a": 1}\ngizli\x00\n')
    missing = tmp_path / "missing.json"

    code, out, err = _run(
        capsys, "ingest", str(broken), str(missing), str(APP_LOG), "--source-id", "s"
    )

    assert code == 1
    assert f"{broken.as_posix()}:2: record cannot be stored" in err
    assert f"{missing.as_posix()}: file not found; nothing from this file was saved" in err
    assert "2 of 3 file(s) failed" in err
    assert APP_LOG.name in out
    assert "gizli" not in out + err and "Traceback" not in err
    counts = count_rows(db)
    assert counts.raw_records == counts.signals + counts.quarantine > 0
    # Dosya hatası gruplamayı engellemez.
    assert f"grouping: signals={counts.signals} " in out
    assert _ungrouped(db) == 0


def _ungrouped(conn) -> int:
    with conn.transaction():
        return conn.execute("SELECT count(*) FROM signals WHERE incident_id IS NULL").fetchone()[0]


def _log(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "log.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


GOOD = '{"ts": "2026-11-20T10:00:00Z", "level": "error", "service": "s", "message": "m"}'
BAD = '{"ts": "gizli-zaman", "level": "error", "service": "s", "message": "gizli-mesaj"}'


def test_ingest_groups_automatically(db, db_url, monkeypatch, capsys, tmp_path):
    _use_database(monkeypatch, db_url)

    code, out, err = _run(capsys, "ingest", str(_log(tmp_path, GOOD)), "--source-id", "s")

    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == (
        "grouping: signals=1 incidents=1 new=1 updated=0 removed=0 needs_triage=1"
    )
    assert _ungrouped(db) == 0


def test_failure_takes_precedence_over_quarantine(db, db_url, monkeypatch, capsys, tmp_path):
    _use_database(monkeypatch, db_url)

    code, out, _ = _run(
        capsys, "ingest", str(_log(tmp_path, BAD)), "missing.json", "--source-id", "s"
    )

    assert code == 1
    assert "quarantined=1" in out and "grouping: " in out


def _break_grouping(conn) -> None:
    """Alım çalışır, gruplama veritabanı hatası alır."""
    with conn.transaction():
        conn.execute(
            """
            CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'incidents refused'; END $$
            """
        )
        conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON incidents "
            "FOR EACH ROW EXECUTE FUNCTION refuse()"
        )


@pytest.mark.parametrize("line", [GOOD, GOOD + "\n" + BAD], ids=["clean", "with-quarantine"])
def test_grouping_failure_is_visible(db, db_url, monkeypatch, capsys, tmp_path, line):
    _use_database(monkeypatch, db_url)
    _break_grouping(db)

    code, out, err = _run(capsys, "ingest", str(_log(tmp_path, line)), "--source-id", "s")

    assert code == 1
    assert "database error" in err and "incidents refused" in err
    assert "records were saved, but grouping did not happen" in err
    assert "grouping:" not in out and "Traceback" not in err
    assert count_rows(db).signals == 1 and _ungrouped(db) == 1


def test_reprocess_after_grouping_failure(db, db_url, monkeypatch, capsys, tmp_path):
    """Gruplanmamış kalan sinyaller sonraki koşuda gruplanır; gruplama hatası yine görünür."""
    _use_database(monkeypatch, db_url)
    _break_grouping(db)
    _run(capsys, "ingest", str(_log(tmp_path, GOOD)), "--source-id", "s")

    code, _, err = _run(capsys, "reprocess")
    assert code == 1
    assert "reprocessed records were saved, but grouping did not happen" in err

    with db.transaction():
        db.execute("DROP TRIGGER refuse ON incidents")
    code, out, err = _run(capsys, "reprocess")
    assert (code, err) == (0, "")
    assert "incidents=1 new=1" in out
    assert _ungrouped(db) == 0


def test_reprocess_reports_records_that_still_fail(db, db_url, monkeypatch, capsys, tmp_path):
    _use_database(monkeypatch, db_url)
    _run(capsys, "ingest", str(_log(tmp_path, GOOD, BAD)), "--source-id", "s")

    for _ in range(2):
        code, out, err = _run(capsys, "reprocess")

        assert (code, err) == (3, "")
        assert "quarantine: checked=1 resolved=0 still_failing=1" in out
        assert "outdated signals: checked=0 updated=0 failed=0" in out
        assert "failed (quarantine row kept): parse_error (adapter: app_log, raw_id: " in out
        assert "grouping: signals=1 incidents=1 new=0 updated=0 removed=0" in out
        assert "gizli" not in out


def test_reprocess_resolves_a_record_after_an_adapter_fix(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    path = _log(tmp_path, GOOD)
    with monkeypatch.context() as patch:
        patch.setattr(cli, "default_adapters", lambda: [])
        assert _run(capsys, "ingest", str(path), "--source-id", "s")[0] == 3

    code, out, err = _run(capsys, "reprocess")

    assert (code, err) == (0, "")
    assert "quarantine: checked=1 resolved=1 still_failing=0" in out
    assert "grouping: signals=1 incidents=1 new=1" in out
    # Çözülen kayıt dosyayla yeniden gelirse yine tekrar sayılır.
    code, out, _ = _run(capsys, "ingest", str(path), "--source-id", "s")
    assert code == 0 and "new=0 duplicate=1" in out


def test_reprocess_database_error_is_loud(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    with db.transaction():
        # Sahiplenme tablosu karantinaya bağlıdır (005): önce o düşürülür.
        db.execute("DROP TABLE quarantine_claims, quarantine")

    code, out, err = _run(capsys, "reprocess")

    assert code == 1
    assert "database error" in err and "quarantine" in err
    assert "grouping did not run" in err
    assert "grouping:" not in out and "Traceback" not in err


def test_reprocess_raw_id_mismatch_exits_with_failure(db, db_url, monkeypatch, capsys, tmp_path):
    _use_database(monkeypatch, db_url)
    _run(capsys, "ingest", str(_log(tmp_path, BAD)), "--source-id", "s")
    with db.transaction():
        db.execute("UPDATE raw_records SET content = 'gizli-degisik'")

    code, out, err = _run(capsys, "reprocess")

    assert code == 1
    assert "does not match its raw_id" in err
    assert "nothing was changed; grouping did not run" in err
    assert "grouping:" not in out
    assert "gizli" not in out + err and "Traceback" not in err


def test_reprocess_with_only_an_old_signal_failing_is_incomplete(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    _run(capsys, "ingest", str(_log(tmp_path, GOOD)), "--source-id", "s")
    monkeypatch.setattr(cli, "default_adapters", lambda: [])

    code, out, err = _run(capsys, "reprocess")

    assert (code, err) == (3, "")
    assert "quarantine: checked=0 resolved=0 still_failing=0" in out
    assert "outdated signals: checked=1 updated=0 failed=1" in out
    assert "failed (old signal kept): no_adapter (adapter: none, raw_id: " in out
    assert "grouping: signals=1 " in out


@pytest.mark.parametrize(
    ("command", "consequence"),
    [
        ("ingest", "records were saved, but grouping did not happen"),
        ("reprocess", "reprocess not confirmed as saved; grouping did not run"),
    ],
)
def test_held_lock_is_a_clear_error(
    db, db_url, monkeypatch, capsys, tmp_path, command, consequence
):
    _use_database(monkeypatch, db_url)
    ingest = ("ingest", str(_log(tmp_path, BAD)), "--source-id", "s")
    if command == "ingest":
        argv = ingest
        lock = f"SELECT pg_advisory_xact_lock({grouping_run._LOCK_ID})"
    else:
        _run(capsys, *ingest)
        argv = ("reprocess",)
        lock = "SELECT 1 FROM quarantine FOR UPDATE"
    monkeypatch.setattr(grouping_run, "LOCK_TIMEOUT_MS", 200)
    monkeypatch.setattr(reprocess_module, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        # Sınır çalışmazsa sunucu bu oturumu kapatır: test asılı kalmaz, düşer.
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute(lock)
        code, _, err = _run(capsys, *argv)

    assert code == 1
    assert "database error" in err and "lock timeout" in err
    assert consequence in err
    assert "gizli" not in err and "Traceback" not in err


def test_reprocess_requires_the_current_schema(empty_db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)

    code, _, err = _run(capsys, "reprocess")

    assert code == 1
    assert "schema is not current" in err and "cribrum db migrate" in err


def test_database_error_stops_and_lists_unprocessed_files(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    with db.transaction():
        db.execute("DROP TABLE quarantine_claims, quarantine, signals")

    code, _, err = _run(capsys, "ingest", str(APP_LOG), "second.json", "--source-id", "s")

    assert code == 1
    assert "database error" in err and "signals" in err
    assert f"{APP_LOG.as_posix()}: not confirmed as saved" in err
    assert "second.json: not processed" in err
    assert "grouping did not run" in err
    with db.transaction():
        assert db.execute("SELECT count(*) FROM raw_records").fetchone() == (0,)


def test_migrate_then_ingest(empty_db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)

    code, _, err = _run(capsys, "ingest", str(APP_LOG), "--source-id", "s")
    assert code == 1
    assert "schema is not current" in err and "cribrum db migrate" in err

    code, out, err = _run(capsys, "db", "migrate")
    assert (code, err) == (0, "")
    assert "applied: 001_initial.sql" in out

    code, out, _ = _run(capsys, "db", "migrate")
    assert code == 0 and "0 migration(s) applied" in out
    assert _run(capsys, "ingest", str(APP_LOG), "--source-id", "s")[0] == 0
    assert count_rows(empty_db) != RowCounts(0, 0, 0)


@pytest.mark.parametrize(
    "argv", [("db", "migrate"), ("ingest", "x.json", "--source-id", "s"), ("reprocess",)]
)
def test_unreachable_server_is_a_clear_error_without_password(monkeypatch, capsys, argv):
    monkeypatch.setenv(
        "CRIBRUM_DATABASE_URL",
        "postgresql://cribrum:s3cr3t@127.0.0.1:1/cribrum_dev?connect_timeout=2",
    )

    code, out, err = _run(capsys, *argv)

    assert code == 1
    assert "database error (cribrum_dev@127.0.0.1:1)" in err
    assert "s3cr3t" not in out + err and "Traceback" not in err


@pytest.mark.parametrize("argv", [(), ("db", "migrate")])
def test_invalid_settings_exit_with_usage_code(monkeypatch, capsys, argv):
    monkeypatch.setenv("CRIBRUM_DATABASE_URL", "postgresql://u:s3cr3t@h/cribrum_prod")

    code, out, err = _run(capsys, *argv)

    assert code == 2
    assert err.startswith("error: ") and "_dev" in err
    assert "s3cr3t" not in out + err


@pytest.mark.parametrize("source_id", ["", "   ", "x" * 201])
def test_invalid_source_id(capsys, source_id):
    code, _, err = _run(capsys, "ingest", "x.json", "--source-id", source_id)

    assert code == 2
    assert "invalid --source-id" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--unknown"],
        ["ingest", "a.json"],
        ["ingest", "--source-id", "s"],
        ["ingest", "a.json", "--source", "s"],
        ["db"],
        ["db", "migrate", "--force"],
        ["reprocess", "--force"],
        ["reprocess", "a.json"],
    ],
)
def test_wrong_usage_is_rejected(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [["--help"], ["ingest", "--help"], ["db", "migrate", "--help"], ["reprocess", "--help"]],
)
def test_help(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 0
    assert "usage: cribrum" in capsys.readouterr().out
