"""`cribrum feedback`: liste, kayıt, kart denetimi ve kullanım hataları. Veritabanı `_test`."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

import cribrum.__main__ as cli
from cribrum.config import Settings
from cribrum.store import Candidate, IncidentSignal, TriageResult, save_triage_result

T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _dev_environment(monkeypatch):
    monkeypatch.delenv("CRIBRUM_ENV", raising=False)
    monkeypatch.delenv("CRIBRUM_DATABASE_URL", raising=False)


def _use_database(monkeypatch, url: str) -> None:
    settings = Settings(env="dev", data_dir=Path("data"), database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _result(conn, incident: str, summary: str = "Ödeme hatası", **fields) -> int:
    seen = [
        IncidentSignal(
            id=f"{incident}-s1",
            source_id="synthetic-test",
            source_type="app_log",
            kind="error",
            entity="payment",
            time=T0,
            title="t",
            body="b",
        )
    ]
    values = {
        "incident_id": incident * 64,
        "signal_ids": (f"{incident}-s1",),
        "cited_signal_ids": (f"{incident}-s1",),
        "status": "suggested",
        "pack_method": "source",
        "attempts": 1,
        "pack": "saas",
        "pack_scores": {"saas": 2.0},
        "candidates": (Candidate("SAAS-04", 2.0),),
        "runbook_id": "SAAS-04",
        "priority": "acil",
        "priority_source": "kind",
        "urgency_evidence": "machine",
        "summary": summary,
        "suggested_action": "eylem",
        "model": "m",
        **fields,
    }
    return save_triage_result(conn, TriageResult(**values), seen).result_id


def _feedback_rows(conn) -> list[tuple]:
    with conn.transaction():
        return conn.execute(
            "SELECT triage_result_id, verdict, correct_runbook_id, no_runbook_fits, "
            "correct_priority FROM triage_feedback ORDER BY id"
        ).fetchall()


def test_list_shows_results_awaiting_feedback_masked_and_escaped(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    first = _result(db, "a", summary="Ödeme \x1b[31m hatası ali@example.com")
    second = _result(
        db,
        "b",
        status="escalated",
        escalation_reason="no_procedure",
        pack_method="none",
        attempts=0,
        cited_signal_ids=(),
        candidates=(),
        pack_scores={},
        runbook_id=None,
        suggested_action=None,
        pack=None,
        priority=None,
        priority_source=None,
        urgency_evidence=None,
        model=None,
    )

    code, out, err = _run(capsys, "feedback", "list")

    assert (code, err) == (0, "")
    assert "triage results awaiting feedback (newest first): 2" in out
    assert out.index(f"result {second}:") < out.index(f"result {first}:")
    assert (
        f"result {first}: suggested priority=acil evidence=machine pack=saas runbook=SAAS-04\n"
        in out
    )
    assert f"result {second}: escalated priority=- evidence=- pack=- runbook=-\n" in out
    assert "summary (signal titles): Ödeme \\x1b[31m hatası [email]\n" in out
    assert "\x1b" not in out and "ali@" not in out


def test_given_feedback_removes_the_result_from_the_list(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    result = _result(db, "a")

    code, out, err = _run(capsys, "feedback", str(result), "--approve")

    assert (code, err) == (0, "")
    assert f"saved for triage result {result}: approved\n" in out
    assert _feedback_rows(db) == [(result, "approved", None, False, None)]
    code, out, _ = _run(capsys, "feedback", "list")
    assert code == 0 and "awaiting feedback (newest first): 0" in out


def test_list_limit(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _result(db, "a")
    newest = _result(db, "b")

    code, out, _ = _run(capsys, "feedback", "list", "--limit", "1")

    assert code == 0 and f"result {newest}:" in out and out.count("result ") == 1


@pytest.mark.parametrize(
    ("argv", "expected", "shown"),
    [
        (("--runbook", "EF-02"), ("corrected", "EF-02", False, None), "(runbook=EF-02)"),
        (("--no-runbook-fits",), ("corrected", None, True, None), "(no runbook fits)"),
        (("--priority", "izle"), ("corrected", None, False, "izle"), "(priority=izle)"),
        (
            ("--runbook", "SAAS-01", "--priority", "mudahale"),
            ("corrected", "SAAS-01", False, "mudahale"),
            "(runbook=SAAS-01, priority=mudahale)",
        ),
    ],
)
def test_corrections_are_saved(db, db_url, monkeypatch, capsys, argv, expected, shown):
    _use_database(monkeypatch, db_url)
    result = _result(db, "a")

    code, out, err = _run(capsys, "feedback", str(result), *argv)

    assert (code, err) == (0, "")
    assert f"saved for triage result {result}: corrected {shown}\n" in out
    assert _feedback_rows(db) == [(result, *expected)]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("--runbook", "SAAS-04"), "same as the result's runbook"),
        (("--priority", "acil"), "same as the result's priority"),
    ],
)
def test_correction_equal_to_the_result_is_refused(db, db_url, monkeypatch, capsys, argv, message):
    _use_database(monkeypatch, db_url)
    result = _result(db, "a")

    code, _, err = _run(capsys, "feedback", str(result), *argv)

    assert code == 2 and message in err and "nothing was saved" in err
    assert _feedback_rows(db) == []


def test_unknown_result_is_a_usage_error(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)

    code, _, err = _run(capsys, "feedback", "999", "--approve")

    assert code == 2 and "triage result was not found (id: 999)" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("feedback", "5"), "give --approve, or a correction"),
        (("feedback", "5", "--approve", "--priority", "izle"), "--approve cannot be combined"),
        (("feedback", "5", "--runbook", "NOPE-01"), "unknown runbook 'NOPE-01'"),
        (("feedback", "5", "--runbook", "kötü\x1b"), "unknown runbook 'kötü\\\\x1b'"),
        (("feedback", "0", "--approve"), "invalid result id"),
        (("feedback", "-3", "--approve"), "invalid result id"),
        (("feedback", "٣", "--approve"), "invalid result id"),
        (("feedback", str(2**63), "--approve"), "invalid result id"),
        (("feedback", "abc", "--approve"), "invalid result id"),
        (("feedback", "5", "--approve", "--limit", "2"), "--limit is only for 'feedback list'"),
        (("feedback", "list", "--approve"), "'feedback list' takes no"),
        (("feedback", "list", "--limit", "0"), "invalid --limit"),
    ],
)
def test_usage_errors_need_no_database(monkeypatch, capsys, argv, message):
    def no_database():
        raise AssertionError("settings must not be read")

    monkeypatch.setattr(cli, "load_settings", no_database)
    code, _, err = _run(capsys, *argv)
    assert code == 2 and message in err
    assert "\x1b" not in err


def test_runbook_and_no_runbook_fits_are_exclusive(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["feedback", "5", "--runbook", "EF-01", "--no-runbook-fits"])
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_free_text_is_not_accepted(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["feedback", "5", "--approve", "--note", "metin"])
    assert exc.value.code == 2


def test_feedback_requires_the_current_schema(empty_db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    code, _, err = _run(capsys, "feedback", "list")
    assert code == 1 and "cribrum db migrate" in err
