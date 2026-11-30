"""Geri bildirim depo erişimi: son triyaj sonuçlarını listeleme ve geri bildirim yazma."""

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.store import (
    Candidate,
    Feedback,
    IncidentSignal,
    TriageResult,
    TriageSummary,
    list_latest_triage_results,
    save_feedback,
    save_triage_result,
)
from db_support import connect_test_db

A = "a" * 64
B = "b" * 64
C = "c" * 64


def _seen(incident_id: str) -> list[IncidentSignal]:
    return [
        IncidentSignal(
            id=f"{incident_id[:1]}-s1",
            source_id="synthetic-test",
            source_type="app_log",
            kind="error",
            entity="payment",
            time=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
            title="Ödeme hatası",
            body="gövde",
        )
    ]


def _suggested(conn: psycopg.Connection, incident_id: str, **overrides) -> int:
    """Geçerli bir öneri yazar (olay satırı gerekmez) ve kimliğini döndürür."""
    seen = _seen(incident_id)
    values = {
        "incident_id": incident_id,
        "signal_ids": (seen[0].id,),
        "cited_signal_ids": (seen[0].id,),
        "status": "suggested",
        "pack": "saas",
        "pack_method": "source",
        "pack_scores": {"saas": 2.0},
        "candidates": (Candidate("PAY-01", 2.0), Candidate("PAY-02", 1.0)),
        "runbook_id": "PAY-01",
        "priority": "mudahale",
        "priority_source": "kind",
        "summary": "Ödeme hatası",
        "suggested_action": "adım",
        "model": "test-model",
        "attempts": 1,
    }
    return save_triage_result(conn, TriageResult(**{**values, **overrides}), seen).result_id


def _escalated(conn: psycopg.Connection, incident_id: str) -> int:
    """Model çağrılmadan yükseltilmiş sonuç: kart ve öncelik yok."""
    seen = _seen(incident_id)
    result = TriageResult(
        incident_id=incident_id,
        signal_ids=(seen[0].id,),
        status="escalated",
        escalation_reason="no_procedure",
        pack_method="none",
        attempts=0,
    )
    return save_triage_result(conn, result, seen).result_id


def _feedback_rows(conn: psycopg.Connection) -> list[tuple]:
    with conn.transaction():
        return conn.execute(
            "SELECT triage_result_id, verdict, correct_runbook_id, no_runbook_fits, "
            "correct_priority FROM triage_feedback ORDER BY id"
        ).fetchall()


def test_latest_result_of_each_incident_is_listed_newest_first(db):
    old_a = _suggested(db, A)
    b = _escalated(db, B)
    new_a = _suggested(db, A, runbook_id="PAY-02", priority="acil", urgency_evidence="machine")

    listed = list_latest_triage_results(db)

    assert [r.id for r in listed] == [new_a, b]
    assert old_a not in [r.id for r in listed]
    assert listed[0] == TriageSummary(
        id=new_a,
        incident_id=A,
        status="suggested",
        priority="acil",
        urgency_evidence="machine",
        pack="saas",
        runbook_id="PAY-02",
        summary="Ödeme hatası",
    )
    assert listed[1].status == "escalated"
    assert (listed[1].priority, listed[1].pack, listed[1].runbook_id) == (None, None, None)
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_awaiting_feedback_lists_only_latest_results_without_feedback(db):
    old_a = _suggested(db, A)
    new_a = _suggested(db, A)
    b = _suggested(db, B)
    c = _suggested(db, C)
    # Eski sonuca verilen geri bildirim yenisini beklemeden çıkarmaz.
    save_feedback(db, Feedback(triage_result_id=old_a, verdict="approved"))
    save_feedback(db, Feedback(triage_result_id=b, verdict="approved"))

    awaiting = [r.id for r in list_latest_triage_results(db, awaiting_feedback=True)]

    assert awaiting == [c, new_a]
    assert [r.id for r in list_latest_triage_results(db, awaiting_feedback=True, limit=1)] == [c]
    assert [r.id for r in list_latest_triage_results(db, limit=2)] == [c, b]


def test_list_limit_must_be_positive(db):
    with pytest.raises(ValueError, match="limit"):
        list_latest_triage_results(db, limit=0)


def test_feedback_is_committed_and_history_is_kept(db, db_url):
    result_id = _suggested(db, A)

    first = save_feedback(db, Feedback(triage_result_id=result_id, verdict="approved"))
    second = save_feedback(
        db,
        Feedback(triage_result_id=result_id, verdict="corrected", runbook_id="PAY-02"),
    )
    third = save_feedback(
        db,
        Feedback(
            triage_result_id=result_id,
            verdict="corrected",
            no_runbook_fits=True,
            priority="acil",
        ),
    )

    assert first < second < third
    assert db.info.transaction_status == TransactionStatus.IDLE
    with connect_test_db(db_url) as other:
        assert _feedback_rows(other) == [
            (result_id, "approved", None, False, None),
            (result_id, "corrected", "PAY-02", False, None),
            (result_id, "corrected", None, True, "acil"),
        ]


def test_correction_to_a_card_that_was_no_candidate_is_allowed(db):
    """Doğru kart aday listesinde olmayabilir; kartın varlığını çağıran denetler."""
    result_id = _suggested(db, A)

    save_feedback(db, Feedback(triage_result_id=result_id, verdict="corrected", runbook_id="DB-07"))

    assert _feedback_rows(db)[0][2] == "DB-07"


def test_no_runbook_fits_is_allowed_for_a_result_without_a_card(db):
    result_id = _escalated(db, A)

    save_feedback(
        db, Feedback(triage_result_id=result_id, verdict="corrected", no_runbook_fits=True)
    )
    save_feedback(db, Feedback(triage_result_id=result_id, verdict="corrected", priority="izle"))

    assert len(_feedback_rows(db)) == 2


@pytest.mark.parametrize(
    ("feedback", "error"),
    [
        ({"verdict": "corrected", "runbook_id": "PAY-01"}, ValueError),
        ({"verdict": "corrected", "priority": "mudahale"}, ValueError),
        ({"verdict": "corrected", "runbook_id": "PAY-01", "priority": "acil"}, ValueError),
        ({"verdict": "corrected"}, psycopg.errors.CheckViolation),
        ({"verdict": "approved", "priority": "acil"}, psycopg.errors.CheckViolation),
        (
            {"verdict": "corrected", "runbook_id": "PAY-02", "no_runbook_fits": True},
            psycopg.errors.CheckViolation,
        ),
        ({"verdict": "corrected", "runbook_id": "pay-02"}, psycopg.errors.CheckViolation),
    ],
)
def test_invalid_feedback_writes_nothing(db, feedback, error):
    result_id = _suggested(db, A)

    with pytest.raises(error):
        save_feedback(db, Feedback(triage_result_id=result_id, **feedback))

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _feedback_rows(db) == []


def test_feedback_for_a_missing_result_is_an_error(db):
    with pytest.raises(LookupError, match="triage result"):
        save_feedback(db, Feedback(triage_result_id=999, verdict="approved"))


def test_feedback_refuses_an_open_transaction(db):
    result_id = _suggested(db, A)
    db.execute("SELECT 1")  # örtük işlem açar

    with pytest.raises(RuntimeError, match="idle connection"):
        save_feedback(db, Feedback(triage_result_id=result_id, verdict="approved"))
