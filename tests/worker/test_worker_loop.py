"""Sürekli çalışan işçi: alım, yedek, gruplama, triyaj; model ve veritabanı kesintisi; birden
çok işçi; durdurma. Model sahtedir; veritabanı `_test`."""

import json
import logging
import os
import signal
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from conftest import FIXTURES
from cribrum.adapters import default_adapters
from cribrum.config import LLMSettings, Settings
from cribrum.core.entities import EntityMap
from cribrum.core.priority import PriorityRules
from cribrum.grouping import group_signals
from cribrum.grouping import run as grouping_run
from cribrum.ingest import IngestLimits, ingest_file, split_file
from cribrum.llm import Completion, LLMHTTPError, LLMTimeoutError, LLMUnreachableError
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.store import insert_raw
from cribrum.store.claims import MAX_CLAIM_ATTEMPTS
from cribrum.triage import PackRouter
from cribrum.worker import loop
from cribrum.worker.inbox import (
    DONE,
    ERROR_SUFFIX,
    FAILED,
    FILE_LOCK_SUFFIX,
    MAX_FILE_ATTEMPTS,
    PROCESSING,
    Inbox,
)
from cribrum.worker.loop import Worker, claim_lease
from db_support import connect_test_db

SOURCES = {"app": "synthetic-app_log", "forms": "synthetic-support_form"}
APP_LOG = FIXTURES / "app_log" / "synthetic_app.jsonl"
FORMS = FIXTURES / "support_form" / "synthetic_forms.csv"
LLM = LLMSettings(base_url="http://127.0.0.1:9/v1", model="test-model", timeout_seconds=5)
ROUTER = PackRouter({name: load_pack(name) for name in PACK_NAMES})
RULES = PriorityRules.load()
ENTITIES = EntityMap.load()
SECRET = "gizli-mesaj"
OLD = time.time() - 3600


class FakeModel:
    """İş parçacığı güvenli sahte model; çağrıları (aşama, istem) olarak kaydeder."""

    def __init__(self, error: Exception | None = None, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.before = None

    def __call__(self, settings, prompt, *, max_tokens, response_format):
        schema = response_format["json_schema"]
        with self.lock:
            self.calls.append((schema["name"], prompt))
        if self.before is not None:
            self.before()
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if schema["name"] == "title_choice":
            answer = {"satir": 1}
        else:
            kinds = schema["schema"]["properties"].get("kinds", {}).get("properties", {})
            answer = {"signals": ["S1"], "runbook_id": "SAAS-04"}
            if kinds:
                answer["kinds"] = {alias: "error" for alias in kinds}
        return Completion(json.dumps(answer), "stop", 10, 5, 0.01)

    def stages(self) -> list[str]:
        return [stage for stage, _ in self.calls]


def _worker(db_url: str, root: Path, model, *, name: str = "w-1-aaa", **kwargs) -> Worker:
    settings = Settings(env="dev", data_dir=root, database_url=db_url)
    inbox = Inbox(root, SOURCES, worker=name, settle_seconds=kwargs.pop("settle", 0))
    kwargs.setdefault("connect", lambda: connect_test_db(db_url))
    return Worker(
        settings,
        LLM,
        inbox,
        adapters=default_adapters(),
        router=ROUTER,
        rules=RULES,
        entities=ENTITIES,
        poll_seconds=0.05,
        name=name,
        complete_fn=model,
        **kwargs,
    )


def _drop(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.utime(temporary, (OLD, OLD))
    temporary.rename(path)
    return path


def _bad_lines(*names: str) -> str:
    # Uygulama günlüğü biçiminde ama zamanı okunamıyor: karantinaya gider.
    return "".join(
        json.dumps({"ts": "dün", "level": "error", "service": "odeme", "message": f"{SECRET}-{n}"})
        + "\n"
        for n in names
    )


def _rows(db: psycopg.Connection, query: str, *params) -> list[tuple]:
    with db.transaction():
        return db.execute(query, params).fetchall()


def _execute(db: psycopg.Connection, query: str) -> None:
    with db.transaction():
        db.execute(query)


def _one(db: psycopg.Connection, query: str, *params):
    return _rows(db, query, *params)[0][0]


def _left(db: psycopg.Connection) -> tuple[int, int]:
    """(çözülmemiş karantina, triyaj bekleyen olay)."""
    return (
        _one(db, "SELECT count(*) FROM quarantine WHERE resolved_at IS NULL"),
        _one(db, "SELECT count(*) FROM incidents WHERE needs_triage"),
    )


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _start(worker: Worker) -> tuple[threading.Thread, dict]:
    result: dict = {}

    def target() -> None:
        result["code"] = worker.run()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, result


def _stop(worker: Worker, thread: threading.Thread, result: dict) -> int:
    worker.request_stop()
    thread.join(30)
    assert not thread.is_alive()
    return result["code"]


def _wait(condition, timeout: float = 60) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture(autouse=True)
def _logs(caplog):
    caplog.set_level(logging.INFO, logger="cribrum.worker")


# --- tek koşu ---------------------------------------------------------------------------


def test_once_loads_falls_back_groups_and_triages(db, db_url, tmp_path, caplog):
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1", "2"))
    _drop(tmp_path / "forms" / FORMS.name, FORMS.read_text("utf-8"))
    model = FakeModel()

    code = _worker(db_url, tmp_path, model).run(once=True)

    assert code == 0
    assert _files(tmp_path) == [
        f"{DONE}/app/bad.jsonl",
        f"{DONE}/app/{APP_LOG.name}",
        f"{DONE}/forms/{FORMS.name}",
    ]
    assert _left(db) == (0, 0)
    assert _one(db, "SELECT count(*) FROM quarantine") == 2
    assert (
        _one(db, "SELECT count(*) FROM signals WHERE provenance->>'method' = 'llm_fallback'") == 2
    )
    incidents = _one(db, "SELECT count(*) FROM incidents")
    assert incidents and _one(db, "SELECT count(DISTINCT incident_id) FROM triage_results") == (
        incidents
    )
    # Her iş bir kez modele gitti; sahiplenmeler bitti, sayaçlar sıfır.
    prompts = [prompt for _, prompt in model.calls]
    assert len(prompts) == len(set(prompts))
    assert model.stages().count("title_choice") == 2
    assert _rows(db, "SELECT DISTINCT attempts, claimed_by FROM quarantine_claims") == [(0, None)]
    assert _rows(db, "SELECT DISTINCT attempts, claimed_by FROM triage_claims") == [(0, None)]
    assert SECRET not in caplog.text
    assert "stopped; " in caplog.text and "files_done=3" in caplog.text


def test_file_that_cannot_be_loaded_goes_to_failed_with_its_reason(db, db_url, tmp_path, caplog):
    nul = tmp_path / "app" / "nul.jsonl"
    nul.parent.mkdir()
    nul.write_bytes(b'{"a": 1}\n' + SECRET.encode() + b"\x00\n")
    os.utime(nul, (OLD, OLD))
    _drop(tmp_path / "app" / "notlar.txt", SECRET)
    _drop(tmp_path / "forms" / "bos.csv", "  \n")

    code = _worker(db_url, tmp_path, FakeModel()).run(once=True)

    assert code == 0
    assert _files(tmp_path / FAILED) == [
        "app/notlar.txt",
        f"app/notlar.txt{ERROR_SUFFIX}",
        "app/nul.jsonl",
        f"app/nul.jsonl{ERROR_SUFFIX}",
        "forms/bos.csv",
        f"forms/bos.csv{ERROR_SUFFIX}",
    ]
    notes = {p.name: p.read_text("utf-8") for p in (tmp_path / FAILED).rglob(f"*{ERROR_SUFFIX}")}
    assert "reason: unsupported file type" in notes[f"notlar.txt{ERROR_SUFFIX}"]
    assert "reason: record cannot be stored" in notes[f"nul.jsonl{ERROR_SUFFIX}"]
    assert "(line 2)" in notes[f"nul.jsonl{ERROR_SUFFIX}"]
    assert "reason: file is empty" in notes[f"bos.csv{ERROR_SUFFIX}"]
    assert all(SECRET not in text for text in notes.values())
    assert _one(db, "SELECT count(*) FROM raw_records") == 0
    assert SECRET not in caplog.text
    assert "file app/nul.jsonl: not loaded (record cannot be stored" in caplog.text


def test_unmapped_and_loose_files_stay_and_are_reported_once(db, db_url, tmp_path, caplog):
    other = _drop(tmp_path / "baska" / "a.jsonl", APP_LOG.read_text("utf-8"))
    loose = _drop(tmp_path / "kok.jsonl", APP_LOG.read_text("utf-8"))
    worker = _worker(db_url, tmp_path, FakeModel())

    thread, result = _start(worker)
    _wait(lambda: caplog.text.count("in the inbox root") == 1)
    time.sleep(0.3)  # birkaç tur daha
    assert _stop(worker, thread, result) == 0

    assert other.exists() and loose.exists()
    assert caplog.text.count("baska/ has no source mapping") == 1
    assert caplog.text.count("kok.jsonl is in the inbox root") == 1
    assert _one(db, "SELECT count(*) FROM raw_records") == 0


def test_stale_file_claim_of_a_dead_worker_is_loaded(db, db_url, tmp_path, caplog):
    claim_dir = tmp_path / PROCESSING / "app" / "w-99-dead.000000000000"
    _drop(claim_dir / APP_LOG.name, APP_LOG.read_text("utf-8"))
    os.utime(claim_dir, (OLD, OLD))

    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0

    assert _files(tmp_path) == [f"{DONE}/app/{APP_LOG.name}"]
    # Eski biçimli (sayısız) klasör bir alma sayılır; yeniden alma ikincisidir.
    assert (
        "file app/synthetic_app.jsonl: taken again after an unfinished load (attempt 2 of 3)"
        in caplog.text
    )
    assert _one(db, "SELECT count(*) FROM raw_records") > 0


def test_files_over_the_limits_go_to_failed_unread(db, db_url, tmp_path, caplog):
    limits = IngestLimits(max_bytes=2000, max_records=5, max_text_chars=5000)
    _drop(tmp_path / "app" / "buyuk.jsonl", '{"m": "' + SECRET * 200 + '"}\n')
    _drop(tmp_path / "app" / "cok.jsonl", "".join(f'{{"n": {n}}}\n' for n in range(6)))
    _drop(tmp_path / "forms" / "genis.csv", ",".join(["sutun"] * 300) + "\n1\n2\n3\n")
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))

    assert _worker(db_url, tmp_path, FakeModel(), limits=limits).run(once=True) == 0

    assert _files(tmp_path / DONE) == [f"app/{APP_LOG.name}"]
    notes = {p.name: p.read_text("utf-8") for p in (tmp_path / FAILED).rglob(f"*{ERROR_SUFFIX}")}
    assert "file is too large" in notes[f"buyuk.jsonl{ERROR_SUFFIX}"]
    assert "more than 5 records" in notes[f"cok.jsonl{ERROR_SUFFIX}"]
    assert "records would hold more than" in notes[f"genis.csv{ERROR_SUFFIX}"]
    assert _one(db, "SELECT count(*) FROM raw_records") == 5
    assert "file limits 0.00 MB / 5 records" in caplog.text
    assert SECRET not in caplog.text


def _failing_ingest(monkeypatch, name: str, error: BaseException, times: int = 99) -> list[str]:
    """`name` adlı dosyanın ilk `times` yüklemesi `error` verir; çağrılar listede."""
    calls: list[str] = []

    def ingest(conn, path, *args, **kwargs):
        calls.append(path.name)
        if path.name == name and calls.count(name) <= times:
            raise error
        return ingest_file(conn, path, *args, **kwargs)

    monkeypatch.setattr(loop, "ingest_file", ingest)
    return calls


@pytest.mark.parametrize("error", [MemoryError(), RuntimeError(SECRET)])
def test_unexpected_error_while_loading_is_tried_three_times_then_failed(
    db, db_url, tmp_path, monkeypatch, caplog, error
):
    _drop(tmp_path / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))
    _drop(tmp_path / "app" / "b.jsonl", _bad_lines("1"))
    calls = _failing_ingest(monkeypatch, "a.jsonl", error)

    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0

    assert calls.count("a.jsonl") == MAX_FILE_ATTEMPTS
    assert _files(tmp_path) == sorted(
        [f"{DONE}/app/b.jsonl", f"{FAILED}/app/a.jsonl", f"{FAILED}/app/a.jsonl{ERROR_SUFFIX}"]
    )
    note = (tmp_path / FAILED / "app" / f"a.jsonl{ERROR_SUFFIX}").read_text("utf-8")
    kind = type(error).__name__
    assert f"reason: unexpected error {kind} at test_worker_loop.py:" in note
    assert "gave up after 3 attempts" in note
    assert "attempt 1 of 3, it will be taken again" in caplog.text
    assert "taken again after an unfinished load (attempt 3 of 3)" in caplog.text
    assert SECRET not in caplog.text and SECRET not in note


def test_file_loads_when_a_later_attempt_works(db, db_url, tmp_path, monkeypatch):
    _drop(tmp_path / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))
    calls = _failing_ingest(monkeypatch, "a.jsonl", MemoryError(), times=1)

    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0

    assert calls == ["a.jsonl", "a.jsonl"]
    assert _files(tmp_path) == [f"{DONE}/app/a.jsonl"]
    assert _one(db, "SELECT count(*) FROM raw_records") == 5


def test_file_whose_worker_was_killed_too_often_is_not_loaded_again(
    db, db_url, tmp_path, monkeypatch, caplog
):
    # Üçüncü almada da ölen işçinin klasörü (SIGKILL, bellek yetmedi): sayaç adında.
    claim_dir = tmp_path / PROCESSING / "app" / "w-99-dead.0123456789ab.t3"
    _drop(claim_dir / "a.jsonl", APP_LOG.read_text("utf-8"))
    os.utime(claim_dir, (OLD, OLD))
    calls = _failing_ingest(monkeypatch, "-", MemoryError())

    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0

    assert calls == []
    assert _files(tmp_path) == [f"{FAILED}/app/a.jsonl", f"{FAILED}/app/a.jsonl{ERROR_SUFFIX}"]
    note = (tmp_path / FAILED / "app" / f"a.jsonl{ERROR_SUFFIX}").read_text("utf-8")
    assert "loading did not finish in 3 attempts" in note
    assert _one(db, "SELECT count(*) FROM raw_records") == 0


def test_files_that_cannot_be_taken_do_not_block_the_rest(db, db_url, tmp_path, caplog):
    for name in ("a", "b", "c"):
        _drop(tmp_path / "app" / f"{name}.jsonl", f'{{"n": "{name}"}}\n')
    # a ve b'nin kilidi başka (canlı) bir işçide: alınamazlar.
    for name in ("a", "b"):
        lock = tmp_path / PROCESSING / "app" / f"{name}.jsonl{FILE_LOCK_SUFFIX}"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("", "utf-8")
    worker = _worker(db_url, tmp_path, FakeModel(), files_per_turn=1)

    assert worker.run(once=True) == 0

    assert _files(tmp_path / DONE) == ["app/c.jsonl"]
    assert (tmp_path / "app" / "a.jsonl").exists() and (tmp_path / "app" / "b.jsonl").exists()
    # Geri çekilme: aynı koşuda yeniden denenmediler.
    assert {p.name: n for p, (n, _) in worker._busy.items()} == {"a.jsonl": 1, "b.jsonl": 1}


def test_busy_file_is_reported_once_and_retried_with_pauses(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(loop, "FILE_RETRY_BASE", 0.0)
    worker = _worker("postgresql:///x_dev", tmp_path, FakeModel())
    path = _drop(tmp_path / "app" / "a.jsonl", "1\n")
    [candidate] = worker.inbox.scan().ready
    for failures in range(1, 5):
        worker._file_busy(candidate, failures)

    assert caplog.text.count("could not be taken 3 times in a row") == 1
    assert path.exists()


def test_unsettled_file_waits(db, db_url, tmp_path):
    path = tmp_path / "app" / "yeni.jsonl"
    path.parent.mkdir()
    path.write_text(APP_LOG.read_text("utf-8"), encoding="utf-8")

    assert _worker(db_url, tmp_path, FakeModel(), settle=60).run(once=True) == 0

    assert path.exists()
    assert _one(db, "SELECT count(*) FROM raw_records") == 0


# --- model ----------------------------------------------------------------------------------


def test_model_down_keeps_files_and_grouping_going_and_releases_work(db, db_url, tmp_path):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1"))
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    down = FakeModel(LLMUnreachableError("LLM server is unreachable"))

    code = _worker(db_url, tmp_path, down).run(once=True)

    assert code == 3
    assert len(_files(tmp_path / DONE)) == 2
    unresolved, pending = _left(db)
    assert unresolved == 1 and pending > 0
    # Tek çağrı, sonra geri çekilme; iş deneme sayılmadan bırakıldı.
    assert down.stages() == ["title_choice"]
    assert _rows(db, "SELECT attempts, claimed_by, last_error FROM quarantine_claims") == [
        (0, None, None)
    ]

    up = FakeModel()
    assert _worker(db_url, tmp_path, up, name="w-2-bbb").run(once=True) == 0
    assert _left(db) == (0, 0)


def test_model_comes_back_while_the_worker_runs(db, db_url, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(loop, "MODEL_RETRY_BASE", 0.05)
    model = FakeModel(LLMHTTPError("LLM server returned HTTP 503", 503))
    worker = _worker(db_url, tmp_path, model)
    thread, result = _start(worker)

    # Model kapalıyken bırakılan dosya yüklenir ve gruplanır.
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    _wait(lambda: _left(db)[1] > 0)
    _wait(lambda: len(model.calls) >= 2)
    assert _one(db, "SELECT count(*) FROM triage_results") == 0
    assert "model not available (LLMHTTPError 503)" in caplog.text

    model.error = None
    _wait(lambda: _left(db) == (0, 0))
    assert _stop(worker, thread, result) == 0
    assert "model is answering again" in caplog.text
    assert _rows(db, "SELECT DISTINCT attempts, claimed_by FROM triage_claims") == [(0, None)]


def test_request_errors_fail_the_item_and_do_not_loop(db, db_url, tmp_path):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1", "2"))
    model = FakeModel(LLMTimeoutError("LLM request timed out"))

    code = _worker(db_url, tmp_path, model).run(once=True)

    assert code == 0
    # Her kayıt bir kez denendi; depo geri çekilmeyle yeniden deneyecek.
    assert model.stages() == ["title_choice", "title_choice"]
    rows = _rows(
        db,
        "SELECT attempts, claimed_by, last_error, retry_at > now(), gave_up_at "
        "FROM quarantine_claims",
    )
    assert rows == [(1, None, "LLMTimeoutError", True, None)] * 2


def test_many_request_errors_in_a_row_pause_the_model(db, db_url, tmp_path, caplog):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines(*"1234567"))
    model = FakeModel(LLMTimeoutError("LLM request timed out"))

    worker = _worker(db_url, tmp_path, model, model_items_per_turn=10)
    code = worker.run(once=True)

    assert code == 3
    assert len(model.calls) == loop.MAX_REQUEST_ERRORS
    assert "model not available (5 request errors in a row)" in caplog.text


def test_unexpected_error_in_model_work_fails_the_item_and_the_loop_goes_on(
    db, db_url, tmp_path, caplog
):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1", "2"))
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    # Programlama hatası: ne sunucu çapında ne isteğe özgü model hatası.
    model = FakeModel(ValueError(SECRET))

    code = _worker(db_url, tmp_path, model).run(once=True)

    assert code == 0
    unresolved, pending = _left(db)
    assert unresolved == 2 and pending > 0
    # Her iş bir kez denendi ve deneme sayıldı (bırakılmadı), hata türüyle yazıldı.
    for table in ("quarantine_claims", "triage_claims"):
        assert _rows(
            db, f"SELECT DISTINCT attempts, claimed_by, last_error, retry_at > now() FROM {table}"
        ) == [(1, None, "ValueError", True)]
    assert len(model.calls) == 2 + pending
    assert "unexpected error ValueError at test_worker_loop.py:" in caplog.text
    assert SECRET not in caplog.text


def test_item_that_always_breaks_the_worker_is_given_up(db, db_url, tmp_path, monkeypatch):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1"))
    model = FakeModel(RuntimeError("bozuk"))
    worker = _worker(db_url, tmp_path, model)
    assert worker.run(once=True) == 0

    retry_now = "UPDATE quarantine_claims SET retry_at = now() - interval '1 second'"
    for _ in range(MAX_CLAIM_ATTEMPTS - 1):
        _execute(db, retry_now)
        assert _worker(db_url, tmp_path, model).run(once=True) == 0

    assert _rows(
        db, "SELECT attempts, last_error, gave_up_at IS NOT NULL FROM quarantine_claims"
    ) == [(MAX_CLAIM_ATTEMPTS, "RuntimeError", True)]
    _execute(db, retry_now)
    calls = len(model.calls)
    assert _worker(db_url, tmp_path, model).run(once=True) == 0
    assert len(model.calls) == calls


def test_unreadable_record_is_given_up_at_once(db, db_url, tmp_path):
    # Boş içerikli JSON: modele gönderilmez, kalıcı başarısız.
    _drop(tmp_path / "app" / "bos.json", "{}")
    model = FakeModel()

    assert _worker(db_url, tmp_path, model).run(once=True) == 0

    assert model.calls == []
    [(error, gave_up)] = _rows(
        db, "SELECT last_error, gave_up_at IS NOT NULL FROM quarantine_claims"
    )
    assert error.startswith("unreadable") and gave_up


# --- birden çok işçi ------------------------------------------------------------------------


def test_two_workers_take_each_file_once(db, db_url, tmp_path):
    lines = [line for line in APP_LOG.read_text("utf-8").split("\n") if line.strip()]
    for number, line in enumerate(lines):
        _drop(tmp_path / "app" / f"{number:03}.jsonl", line + "\n")
    down = FakeModel(LLMUnreachableError("unreachable"))
    workers = [_worker(db_url, tmp_path, down, name=f"w-{n}-ccc") for n in (1, 2)]

    running = [_start(w) for w in workers]
    _wait(lambda: len(_files(tmp_path / DONE)) == len(lines))
    codes = [_stop(w, t, r) for w, (t, r) in zip(workers, running, strict=True)]

    assert codes == [0, 0]
    assert _files(tmp_path) == sorted(f"{DONE}/app/{n:03}.jsonl" for n in range(len(lines)))
    assert sum(w.counts["files_done"] for w in workers) == len(lines)
    assert _one(db, "SELECT count(*) FROM raw_records") == len(lines)


def test_two_workers_never_send_the_same_work_twice(db, db_url, tmp_path):
    ingest_file(db, APP_LOG, "synthetic-app_log", default_adapters())
    ingest_file(db, FORMS, "synthetic-support_form", default_adapters())
    bad = _drop(tmp_path / "pre" / "bad.jsonl", _bad_lines(*"123456"))
    ingest_file(db, bad, "synthetic-app_log", default_adapters())
    group_signals(db)
    unresolved, pending = _left(db)
    assert unresolved == 6 and pending > 1
    model = FakeModel(delay=0.05)
    workers = [_worker(db_url, tmp_path / "inbox", model, name=f"w-{n}-ddd") for n in (1, 2)]

    running = [_start(w) for w in workers]
    _wait(lambda: _left(db) == (0, 0))
    codes = [_stop(w, t, r) for w, (t, r) in zip(workers, running, strict=True)]

    assert codes == [0, 0]
    prompts = [prompt for _, prompt in model.calls]
    assert len(prompts) == len(set(prompts))
    assert model.stages().count("title_choice") == 6
    # İki işçi de model işi yaptı.
    assert all(
        w.counts["fallback_resolved"]
        + sum(v for k, v in w.counts.items() if k.startswith("triage_"))
        for w in workers
    )
    assert (
        _one(db, "SELECT count(*) FROM signals WHERE provenance->>'method' = 'llm_fallback'") == 6
    )


# --- veritabanı -----------------------------------------------------------------------------


def test_lost_connection_is_reopened(db, db_url, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(loop, "DB_RETRY_BASE", 0.05)
    worker = _worker(db_url, tmp_path, FakeModel())
    thread, result = _start(worker)
    _wait(lambda: worker._conn is not None)
    pid = worker._conn.info.backend_pid

    _rows(db, "SELECT pg_terminate_backend(%s)", pid)
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    _wait(lambda: len(_files(tmp_path / DONE)) == 1)
    _wait(lambda: _left(db) == (0, 0))

    assert _stop(worker, thread, result) == 0
    assert "database connection restored" in caplog.text
    assert worker._conn is None


def test_unreachable_database_once_fails_without_showing_the_password(tmp_path, caplog):
    url = "host=127.0.0.1 port=1 dbname=cribrum_test user=cribrum password=gizli-parola"

    def refuse():
        raise psycopg.OperationalError("connection failed: password gizli-parola rejected")

    worker = _worker(url, tmp_path, FakeModel(), connect=refuse)

    assert worker.run(once=True) == 1
    assert "gizli-parola" not in caplog.text
    assert "connection failed: password **** rejected; retrying in" in caplog.text


def test_database_comes_back(db_url, db, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(loop, "DB_RETRY_BASE", 0.05)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise psycopg.OperationalError("server closed the connection")
        return connect_test_db(db_url)

    worker = _worker(db_url, tmp_path, FakeModel(), connect=flaky)
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    thread, result = _start(worker)
    _wait(lambda: len(_files(tmp_path / DONE)) == 1)

    assert _stop(worker, thread, result) == 0
    assert len(attempts) == 3
    assert caplog.text.count("server closed the connection; retrying in") == 2


def test_outdated_schema(empty_db, db_url, tmp_path, caplog):
    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 1
    assert "database schema is not current" in caplog.text
    assert "cribrum db migrate" in caplog.text


def test_lock_wait_while_loading_releases_the_file(db, db_url, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(loop, "SESSION_LOCK_TIMEOUT_MS", 300)
    path = _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    # Aynı kayıtları yazan, commit etmemiş başka bir işlem: alım onu bekler.
    with connect_test_db(db_url) as other, other.transaction():
        for item in split_file(APP_LOG, "synthetic-app_log", datetime.now(UTC)):
            insert_raw(other, item.record)

        assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0

        assert path.exists()
        assert "not loaded now (database error" in caplog.text
        assert "LockNotAvailable" in caplog.text
        raise psycopg.Rollback()

    assert _worker(db_url, tmp_path, FakeModel()).run(once=True) == 0
    assert _files(tmp_path / DONE) == [f"app/{APP_LOG.name}"]
    assert _one(db, "SELECT count(*) FROM raw_records") == 5


def test_grouping_waits_for_another_grouping(db, db_url, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(grouping_run, "LOCK_TIMEOUT_MS", 200)
    _drop(tmp_path / "app" / APP_LOG.name, APP_LOG.read_text("utf-8"))
    worker = _worker(db_url, tmp_path, FakeModel())
    with connect_test_db(db_url) as other, other.transaction():
        other.execute("SELECT pg_advisory_xact_lock(%s)", (grouping_run._LOCK_ID,))
        thread, result = _start(worker)
        _wait(lambda: "grouping postponed" in caplog.text)
        assert _one(db, "SELECT count(*) FROM incidents") == 0
    _wait(lambda: _left(db) == (0, 0) and _one(db, "SELECT count(*) FROM incidents") > 0)
    assert _stop(worker, thread, result) == 0


# --- durdurma ---------------------------------------------------------------------------


def test_stop_signal_interrupts_the_model_call_and_releases_the_claim(db, db_url, tmp_path, caplog):
    _drop(tmp_path / "app" / "bad.jsonl", _bad_lines("1"))
    model = FakeModel()
    worker = _worker(db_url, tmp_path, model)
    model.before = lambda: worker._on_signal(signal.SIGINT, None)

    assert worker.run() == 0

    assert worker.stopping
    assert len(model.calls) == 1
    assert _rows(db, "SELECT attempts, claimed_by FROM quarantine_claims") == [(0, None)]
    assert _left(db)[0] == 1
    assert "signal SIGINT received" in caplog.text
    assert "model call interrupted by the stop signal" in caplog.text


def test_second_signal_stops_at_once(db_url, tmp_path):
    worker = _worker(db_url, tmp_path, FakeModel())
    worker.request_stop()
    with pytest.raises(KeyboardInterrupt):
        worker._on_signal(signal.SIGINT, None)


def test_stop_finishes_the_current_file(db, db_url, tmp_path, monkeypatch):
    _drop(tmp_path / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))
    _drop(tmp_path / "app" / "b.jsonl", _bad_lines("1"))
    model = FakeModel()
    worker = _worker(db_url, tmp_path, model)

    def ingest_then_stop(*args, **kwargs):
        report = ingest_file(*args, **kwargs)
        worker.request_stop()
        return report

    monkeypatch.setattr(loop, "ingest_file", ingest_then_stop)

    assert worker.run() == 0

    assert _files(tmp_path) == [f"{DONE}/app/a.jsonl", "app/b.jsonl"]
    assert model.calls == []
    assert _one(db, "SELECT count(*) FROM raw_records") > 0


def test_claim_lease_covers_the_worst_model_time():
    assert claim_lease(LLM).total_seconds() == 600
    slow = LLMSettings(base_url=LLM.base_url, model="m", timeout_seconds=300)
    assert claim_lease(slow).total_seconds() == 2 * 3 * 300 + 120
