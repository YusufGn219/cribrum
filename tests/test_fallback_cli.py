"""`cribrum reprocess --llm`: çıktı, çıkış kodları (art arda atlamada durma dahil), gruplama,
tutarsız satır ve ham metnin yazılmaması.

Model sahtedir; veritabanı `_test`.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import cribrum.__main__ as cli
from cribrum.config import Settings
from cribrum.core.adapter import Rejected
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.fallback import run as fallback_run
from cribrum.llm import Completion, LLMTimeoutError, LLMUnreachableError
from cribrum.store import insert_quarantine, insert_raw, insert_signal

RECEIVED = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _dev_environment(monkeypatch):
    for name in (
        "CRIBRUM_ENV",
        "CRIBRUM_DATABASE_URL",
        "CRIBRUM_LLM_BASE_URL",
        "CRIBRUM_LLM_MODEL",
        "CRIBRUM_LLM_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("the real model must not be called")

    monkeypatch.setattr(fallback_run, "complete", forbidden)


def _use_model(monkeypatch, *replies) -> list[str]:
    queue = list(replies)
    prompts: list[str] = []

    def fake(settings, prompt, **kwargs):
        prompts.append(prompt)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return Completion(json.dumps(reply), "stop", 10, 5, 0.25)

    monkeypatch.setattr(fallback_run, "complete", fake)
    return prompts


def _use_database(monkeypatch, url: str) -> None:
    settings = Settings(env="dev", data_dir=Path("data"), database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _quarantine(conn, content: str) -> RawRecord:
    raw = RawRecord(source_id="synthetic-test", content=content, received_at=RECEIVED)
    with conn.transaction():
        insert_raw(conn, raw)
        insert_quarantine(conn, Rejected(raw.raw_id, "no_adapter", "gizlidetay"))
    return raw


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _rows(conn, query: str) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query).fetchall()


def test_fallback_resolves_groups_and_prints_no_record_text(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    raw = _quarantine(db, "gizlibaslik ödeme sayfası açılmıyor\nikinci gizli satır")
    _use_model(monkeypatch, {"satir": 1})

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert (code, err) == (0, "")
    assert "quarantine: checked=1 resolved=0 still_failing=1" in out
    assert "llm fallback: model cyankiwi/" in out
    assert f"[1] raw {raw.raw_id[:12]}: resolved (title: candidate 1 of 2; entity: payment" in out
    assert "llm fallback: checked=1 resolved=1 already_resolved=0 unreadable=0" in out
    assert "grouping: signals=1 incidents=1 new=1" in out
    assert "gizli" not in out + err
    assert _rows(db, "SELECT count(*) FROM incidents WHERE needs_triage") == [(1,)]


def test_records_left_in_quarantine_make_the_run_incomplete(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _quarantine(db, "")
    _quarantine(db, "gizli ödeme hatası")
    _use_model(monkeypatch, "bozuk", "bozuk")

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert (code, err) == (3, "")
    assert "still quarantined (unreadable: empty; not sent to the model)" in out
    assert "still quarantined (invalid_output; attempts=2 duration=0.50s)" in out
    assert "resolved=0 already_resolved=0 unreadable=1 invalid_output=1" in out
    assert "grouping: signals=0" in out and "gizli" not in out


def test_limit_counts_only_records_sent_to_the_fallback(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    for number in range(3):
        _quarantine(db, f"Kayıt numarası {number} burada")
    prompts = _use_model(monkeypatch, {"satir": 1}, {"satir": 1})

    code, out, _ = _run(capsys, "reprocess", "--llm", "--limit", "2")

    assert code == 0 and len(prompts) == 2
    assert "at most 2 record(s)" in out and "checked=2 resolved=2" in out
    assert _rows(db, "SELECT count(*) FROM quarantine WHERE resolved_at IS NULL") == [(1,)]


def test_skipped_record_is_reported(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    raw = _quarantine(db, "gizli ödeme hatası")
    _use_model(monkeypatch, LLMTimeoutError("süre"))

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert (code, err) == (3, "")
    assert f"[1] raw {raw.raw_id[:12]}: skipped (LLMTimeoutError); still quarantined" in out
    assert "skipped=1" in out


def test_server_error_stops_but_keeps_and_groups_what_was_saved(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _quarantine(db, "Birinci kayıt burada")
    _quarantine(db, "İkinci kayıt burada")
    _use_model(monkeypatch, {"satir": 1}, LLMUnreachableError("LLM server is unreachable"))

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert code == 1
    assert "unreachable" in err and "signals saved before the error are kept" in err
    assert "checked=1 resolved=1" in out
    assert "grouping: signals=1 incidents=1" in out
    assert "Traceback" not in err


def test_consecutive_skips_stop_with_1_and_group_what_was_saved(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    skips = fallback_run.MAX_CONSECUTIVE_SKIPS
    # Bir çözülen, ardından art arda `skips` atlanan, en sona hiç denenmeyen bir kayıt.
    for number in range(skips + 2):
        _quarantine(db, f"Kayıt numarası {number} burada")
    prompts = _use_model(monkeypatch, {"satir": 1}, *[LLMTimeoutError("süre")] * skips)

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert code == 1 and len(prompts) == skips + 1
    assert f"{skips} records in a row were skipped after model request errors" in err
    assert "(last: LLMTimeoutError); stopping" in err
    assert "llm fallback stopped; signals saved before the error are kept" in err
    assert f"checked={skips + 1} resolved=1 " in out and f"skipped={skips}" in out
    assert "grouping: signals=1 incidents=1 new=1" in out
    assert "Traceback" not in err
    assert _rows(db, "SELECT count(*) FROM incidents") == [(1,)]
    assert _rows(db, "SELECT count(*) FROM quarantine WHERE resolved_at IS NULL") == [(skips + 1,)]


def test_inconsistent_row_is_reported_and_does_not_stop_the_run(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    broken = _quarantine(db, "gizli tutarsız kayıt")
    with db.transaction():
        insert_signal(
            db,
            Signal(
                raw_ref=broken.raw_id,
                source_id=broken.source_id,
                source_type="support_form",
                received_at=RECEIVED,
                title="önceden yazılmış",
                confidence=1.0,
                provenance=Provenance(adapter="t", adapter_version="1.0", method="deterministic"),
            ),
        )
    _quarantine(db, "Sağlam kayıt burada")
    _use_model(monkeypatch, {"satir": 1}, {"satir": 1})

    code, out, err = _run(capsys, "reprocess", "--llm")

    assert (code, err) == (3, "")
    assert (
        f"raw {broken.raw_id[:12]}: still quarantined (unstorable: UniqueViolation; attempts=1"
        in out
    )
    assert "resolved=1 already_resolved=0 unreadable=0 invalid_output=0 unstorable=1" in out
    assert "grouping: signals=2" in out and "gizli" not in out


def test_without_llm_the_model_is_not_called(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _quarantine(db, "gizli ödeme hatası")

    code, out, _ = _run(capsys, "reprocess")

    assert code == 3 and "llm fallback" not in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("reprocess", "--limit", "2"), "--limit needs --llm"),
        (("reprocess", "--llm", "--limit", "0"), "invalid --limit"),
    ],
)
def test_usage_errors(monkeypatch, capsys, argv, message):
    def no_database():
        raise AssertionError("settings must not be read")

    monkeypatch.setattr(cli, "load_settings", no_database)
    code, _, err = _run(capsys, *argv)
    assert code == 2 and message in err


def test_invalid_model_settings_are_a_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("CRIBRUM_LLM_MODEL", "iki kelime")
    code, _, err = _run(capsys, "reprocess", "--llm")
    assert code == 2 and "CRIBRUM_LLM_MODEL" in err
