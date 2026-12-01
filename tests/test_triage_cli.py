"""`cribrum triage`: çıktı, çıkış kodları ve ham metnin yazılmaması. Model sahtedir."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import cribrum.__main__ as cli
from cribrum.config import Settings
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.grouping import group_signals
from cribrum.llm import Completion, LLMHTTPError, LLMTimeoutError, LLMUnreachableError
from cribrum.store import insert_raw, insert_signal, list_pending_incidents
from cribrum.triage import run as triage_run
from model_support import fill_urgent

T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
# `kinds`: test sinyallerinin türü bilinmiyor.
GOOD = {"signals": ["S1"], "runbook_id": "SAAS-04", "kinds": {"S1": "error"}}


@pytest.fixture(autouse=True)
def _dev_environment(monkeypatch):
    for name in ("CRIBRUM_ENV", "CRIBRUM_DATABASE_URL", "CRIBRUM_LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("the real model must not be called")

    monkeypatch.setattr(triage_run, "complete", forbidden)


def _use_model(monkeypatch, *replies) -> None:
    queue = list(replies)

    def fake(settings, prompt, **kwargs):
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = fill_urgent(json.dumps(reply), kwargs["response_format"])
        return Completion(text, "stop", 10, 5, 0.25)

    monkeypatch.setattr(triage_run, "complete", fake)


def _use_database(monkeypatch, url: str) -> None:
    settings = Settings(env="dev", data_dir=Path("data"), database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _add(
    conn,
    number: int,
    source_id: str = "synthetic-app_log",
    title: str = "disk dolu gizlibaslik",
    source_type: str = "app_log",
) -> None:
    raw = RawRecord(source_id=source_id, content=f"c{number}", received_at=T0)
    insert_raw(conn, raw)
    insert_signal(
        conn,
        Signal(
            raw_ref=raw.raw_id,
            source_id=source_id,
            source_type=source_type,
            received_at=T0 + timedelta(hours=number),
            title=title,
            body="Diskte boş alan kalmadı gizligovde",
            confidence=1.0,
            provenance=Provenance(adapter="a", adapter_version="1.0", method="deterministic"),
        ),
    )
    conn.commit()
    group_signals(conn)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_triage_prints_results_without_signal_bodies(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1, title="disk\ndolu \x1b[31m 0532 123 45 67")
    _use_model(monkeypatch, GOOD)

    code, out, err = _run(capsys, "triage")

    assert (code, err) == (0, "")
    assert "pending incidents: 1\n" in out
    assert "suggested pack=saas method=source\n" in out
    with db.transaction():
        (result_id,) = db.execute("SELECT id FROM triage_results").fetchone()
    assert f"suggested pack=saas method=source\n  result id: {result_id}\n" in out
    assert "priority: acil (source: phrase)\n" in out
    assert "urgency evidence: machine (a machine source reports it)\n" in out
    assert "runbook: SAAS-04\n" in out
    assert "summary (signal titles): disk dolu [31m [telefon]\n" in out
    assert "action (runbook): En çok yer kaplayan" in out
    assert "triage: processed=1 suggested=1 escalated=0 skipped=0 still_pending=0\n" in out
    assert "gizli" not in out and "\x1b" not in out and "0532" not in out

    code, out, _ = _run(capsys, "triage")
    assert code == 0 and "pending incidents: 0\n" in out


def test_limit_and_source_filter(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)
    _add(db, 2, "other")
    _add(db, 3, "other")
    _use_model(monkeypatch, GOOD)

    code, out, _ = _run(capsys, "triage", "--source-id", " other ", "--limit", "1")

    assert code == 0 and "processed=1" in out and "method=keywords" in out
    assert len(list_pending_incidents(db)) == 2


def test_pack_can_be_forced_and_labels_ignored(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)

    code, out, _ = _run(capsys, "triage", "--pack", "efatura")
    assert code == 0 and "pack=efatura method=forced" in out

    _add(db, 2)
    _use_model(monkeypatch, GOOD)
    code, out, _ = _run(capsys, "triage", "--ignore-source-labels")
    assert code == 0 and "pack=saas method=keywords" in out


def test_unreachable_server_fails_and_keeps_the_rest_pending(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)
    _add(db, 2)
    _use_model(monkeypatch, GOOD, LLMUnreachableError("LLM server is unreachable at x"))

    code, out, err = _run(capsys, "triage")

    assert code == 1
    assert "[1/2]" in out and "processed=" not in out
    assert "error: LLM server is unreachable at x\n" in err
    assert "results saved before the error: 1" in err
    assert len(list_pending_incidents(db)) == 1


def test_unverified_urgent_is_escalated_and_shows_the_card(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1, source_type="support_form")
    _use_model(monkeypatch, GOOD)

    code, out, err = _run(capsys, "triage")

    assert (code, err) == (0, "")
    assert "escalated (unverified_urgent) pack=saas" in out
    assert "priority: acil (source: phrase)\n" in out
    assert "urgency evidence: unverified (user text or a model-given kind only" in out
    assert "runbook: SAAS-04\n" in out and "action (runbook): En çok yer kaplayan" in out
    assert "triage: processed=1 suggested=0 escalated=1 skipped=0 still_pending=0\n" in out


def test_machine_signal_urgent_only_by_model_kind_is_explained_as_unverified(
    db, db_url, monkeypatch, capsys
):
    """Makine kaynağı ama acilliği yalnız modelin verdiği türden: açıklama bunu da kapsar."""
    _use_database(monkeypatch, db_url)
    _add(db, 1, title="kuyruk işçisi yeniden başladı")
    _use_model(monkeypatch, {**GOOD, "kinds": {"S1": "outage"}})

    code, out, err = _run(capsys, "triage")

    assert (code, err) == (0, "")
    assert "priority: acil (source: model_kind)\n" in out
    assert (
        "urgency evidence: unverified (user text or a model-given kind only, "
        "no machine report nearby; escalated to a human)\n"
    ) in out
    assert "escalated (unverified_urgent)" in out


def test_skipped_incident_exits_with_3_and_prints_only_its_id(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)
    _add(db, 2)
    _use_model(monkeypatch, LLMHTTPError("too large", 413), GOOD)
    first = list_pending_incidents(db)[0].id

    code, out, err = _run(capsys, "triage")

    assert (code, err) == (3, "")
    assert f"[1/2] incident {first[:12]}: skipped (LLMHTTPError 413); no result saved" in out
    assert "processed=1 suggested=1 escalated=0 skipped=1 still_pending=0\n" in out
    assert f"skipped incidents (still pending): {first[:12]}\n" in out
    # Atlanan olayın satırında başlık yok; gövde hiç yazılmaz.
    (skipped_line,) = [line for line in out.splitlines() if ": skipped (" in line]
    assert "gizli" not in skipped_line and "gizligovde" not in out
    assert [i.id for i in list_pending_incidents(db)] == [first]


def test_many_skips_in_a_row_stop_with_1(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    for number in range(1, 7):
        _add(db, number)
    _use_model(monkeypatch, *[LLMTimeoutError("slow")] * 5)

    code, out, err = _run(capsys, "triage")

    assert code == 1
    assert out.count(": skipped (LLMTimeoutError)") == 5 and "processed=" not in out
    assert "5 incidents in a row were skipped" in err
    assert "results saved before the error: 0; skipped: 5" in err
    assert len(list_pending_incidents(db)) == 6


def test_database_error_during_triage_does_not_leak_signal_text(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)
    _add(db, 2)
    # Sunucu hatasının DETAIL alanı satır içeriğini (başlıklardan oluşan özeti) taşır.
    with db.transaction():
        db.execute(
            "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'refused' USING DETAIL = NEW.summary; END $$"
        )
        db.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON triage_results "
            "FOR EACH ROW EXECUTE FUNCTION refuse()"
        )
    _use_model(monkeypatch, GOOD)

    code, out, err = _run(capsys, "triage")

    assert code == 1
    assert "database error (" in err and "refused" in err
    assert "results saved before the error: 0" in err
    assert "gizli" not in out + err and "[1/2]" not in out
    assert len(list_pending_incidents(db)) == 2


def test_incident_left_pending_exits_with_3(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    _add(db, 1)

    def changing(settings, prompt, **kwargs):
        with db.transaction():
            db.execute("UPDATE signals SET title = 'yeni'")
        return Completion(json.dumps(GOOD), "stop", 1, 1, 0.1)

    monkeypatch.setattr(triage_run, "complete", changing)

    code, out, _ = _run(capsys, "triage")

    assert code == 3
    assert "still pending: signals changed" in out and "still_pending=1" in out


def test_outdated_schema_is_reported(empty_db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)

    code, out, err = _run(capsys, "triage")

    assert (code, out) == (1, "")
    assert "cribrum db migrate" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--limit", "0"], "invalid --limit"),
        (["--limit", "9999999999999999999"], "invalid --limit"),
        (["--source-id", "  "], "invalid --source-id"),
    ],
)
def test_invalid_values_are_usage_errors(capsys, argv, message):
    code, out, err = _run(capsys, "triage", *argv)

    assert (code, out) == (2, "")
    assert message in err


def test_invalid_llm_setting_is_a_usage_error(monkeypatch, capsys):
    monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", "nonsense")

    code, _, err = _run(capsys, "triage")

    assert code == 2 and "CRIBRUM_LLM_BASE_URL" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--pack", "yok"],
        ["--limit", "x"],
        ["--lim", "1"],
        ["--unknown"],
        ["--pack", "saas", "--ignore-source-labels"],
    ],
)
def test_wrong_usage_is_rejected(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(["triage", *argv])

    assert info.value.code == 2
