"""Triyaj depo erişimi: bekleyen olaylar, sinyaller, sonuç yazımı (gerçek Postgres)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.grouping import group_signals, run
from cribrum.store import (
    Candidate,
    IncidentSignal,
    TriageResult,
    find_corroborated_elsewhere,
    insert_raw,
    insert_signal,
    list_pending_incidents,
    load_incident_signals,
    repository,
    save_triage_result,
    update_signal,
)
from db_support import connect_test_db

START = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _signal(name: str, minutes: float = 0, **overrides) -> tuple[RawRecord, Signal]:
    source_id = overrides.get("source_id", "synthetic-test")
    raw = RawRecord(source_id=source_id, content=name, received_at=START)
    values = {
        "raw_ref": raw.raw_id,
        "source_id": source_id,
        "source_type": "app_log",
        "received_at": raw.received_at,
        "occurred_at": START + timedelta(minutes=minutes),
        "entity": "payment",
        "kind": "error",
        "title": name,
        "body": f"gövde {name}",
        "confidence": 1.0,
        "provenance": Provenance(adapter="test", adapter_version="1.0", method="deterministic"),
    }
    return raw, Signal(**{**values, **overrides})


def _load(conn: psycopg.Connection, *pairs: tuple[RawRecord, Signal]) -> None:
    with conn.transaction():
        for raw, signal in pairs:
            insert_raw(conn, raw)
            insert_signal(conn, signal)


def _rows(conn: psycopg.Connection, query: str) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query).fetchall()


def _flags(conn: psycopg.Connection) -> list[bool]:
    return [r[0] for r in _rows(conn, "SELECT needs_triage FROM incidents ORDER BY first_at")]


def _read_one(conn: psycopg.Connection) -> tuple[str, list[IncidentSignal]]:
    """Tek olay yükler, gruplar ve triyajın okuyacağı hâliyle döndürür."""
    _load(conn, _signal("a"))
    group_signals(conn)
    (incident,) = list_pending_incidents(conn)
    return incident.id, load_incident_signals(conn, incident.id)


def _escalated(incident_id: str, seen: list[IncidentSignal]) -> TriageResult:
    return TriageResult(
        incident_id=incident_id,
        signal_ids=tuple(s.id for s in seen),
        status="escalated",
        escalation_reason="no_procedure",
        pack_method="none",
        attempts=0,
    )


def test_grouping_lock_id_matches_the_grouping_run():
    assert repository.GROUPING_LOCK_ID == run._LOCK_ID


def test_pending_incidents_are_ordered_filtered_and_limited(db):
    _load(
        db,
        _signal("late", 200),
        _signal("early", 0, source_id="synthetic-other"),
        _signal("mid", 100),
        _signal("closed", 300),
    )
    group_signals(db)
    with db.transaction():
        db.execute(
            "UPDATE incidents SET needs_triage = false WHERE first_at = %s",
            (START + timedelta(minutes=300),),
        )

    def minutes(**kwargs) -> list[float]:
        found = list_pending_incidents(db, **kwargs)
        return [(i.first_at - START).total_seconds() / 60 for i in found]

    assert minutes() == [0, 100, 200]
    assert minutes(limit=2) == [0, 100]
    assert minutes(source_id="synthetic-test") == [100, 200]
    assert minutes(source_id="synthetic-test", limit=1) == [100]
    assert minutes(source_id="yok") == []
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_equal_start_times_are_ordered_by_id(db):
    _load(db, _signal("a"), _signal("b", entity="search"), _signal("c", entity="auth"))
    group_signals(db)

    ids = [i.id for i in list_pending_incidents(db)]

    assert len(ids) == 3
    assert ids == sorted(ids)


def test_source_filter_returns_the_whole_incident(db):
    _load(db, _signal("a"), _signal("b", 1, source_id="synthetic-other"))
    group_signals(db)

    (incident,) = list_pending_incidents(db, source_id="synthetic-other")

    assert incident.signal_count == 2
    assert incident.entities == ("payment",)
    assert incident.source_types == ("app_log",)
    assert incident.kinds == ("error",)


def test_limit_must_be_positive(db):
    with pytest.raises(ValueError, match="limit"):
        list_pending_incidents(db, limit=0)


def test_incident_signals_are_ordered_and_leave_no_open_transaction(db):
    second = _signal("second", 5)
    first = _signal("first", occurred_at=None)
    _load(db, second, first, _signal("elsewhere", entity="search"))
    group_signals(db)
    incident = next(i for i in list_pending_incidents(db) if i.entities == ("payment",))

    signals = load_incident_signals(db, incident.id)

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert [s.title for s in signals] == ["first", "second"]
    assert signals[0] == IncidentSignal(
        id=first[1].id,
        source_id="synthetic-test",
        source_type="app_log",
        kind="error",
        entity="payment",
        time=START,
        title="first",
        body="gövde first",
    )
    assert load_incident_signals(db, "f" * 64) == []


def test_result_is_stored_committed_and_closes_the_flag(db, db_url):
    incident_id, seen = _read_one(db)
    result = TriageResult(
        incident_id=incident_id,
        signal_ids=(seen[0].id,),
        cited_signal_ids=(seen[0].id,),
        status="suggested",
        pack="saas",
        pack_method="keywords",
        pack_scores={"saas": 2.5, "efatura": 0.0},
        candidates=(Candidate("PAY-01", 2.5), Candidate("PAY-02", 1.0)),
        runbook_id="PAY-01",
        priority="mudahale",
        priority_source="phrase",
        summary="özet\x00",
        suggested_action="adım",
        model="test-model",
        attempts=2,
        duration_seconds=1.25,
        prompt_tokens=300,
        completion_tokens=40,
    )

    saved = save_triage_result(db, result, seen)

    assert saved.triage_closed is True
    assert db.info.transaction_status == TransactionStatus.IDLE
    with connect_test_db(db_url) as other:
        assert _flags(other) == [False]
        ((row,),) = _rows(other, "SELECT to_jsonb(t) FROM triage_results t")
    assert row.pop("created_at") is not None
    assert row == {
        "id": saved.result_id,
        "incident_id": incident_id,
        "signal_ids": [seen[0].id],
        "cited_signal_ids": [seen[0].id],
        "status": "suggested",
        "escalation_reason": None,
        "pack": "saas",
        "pack_method": "keywords",
        "pack_scores": {"saas": 2.5, "efatura": 0.0},
        "candidates": [
            {"runbook_id": "PAY-01", "score": 2.5},
            {"runbook_id": "PAY-02", "score": 1.0},
        ],
        "runbook_id": "PAY-01",
        "priority": "mudahale",
        "priority_source": "phrase",
        "urgency_evidence": None,
        "summary": "özet\\x00",
        "suggested_action": "adım",
        "model": "test-model",
        "attempts": 2,
        "duration_seconds": 1.25,
        "prompt_tokens": 300,
        "completion_tokens": 40,
    }
    assert list_pending_incidents(db) == []


def test_closed_flag_stays_closed_without_new_information_and_reopens_with_it(db):
    incident_id, seen = _read_one(db)
    save_triage_result(db, _escalated(incident_id, seen), seen)

    group_signals(db)
    assert _flags(db) == [False]
    # Aynı kaynak türü ve tür: gruplama kuralına göre yeni bilgi değil.
    _load(db, _signal("same", 1))
    group_signals(db)
    assert _flags(db) == [False]

    _load(db, _signal("new", 2, source_type="status_page"))
    group_signals(db)

    assert _flags(db) == [True]
    assert [i.id for i in list_pending_incidents(db)] == [incident_id]
    assert _rows(db, "SELECT count(*) FROM triage_results") == [(1,)]


@pytest.mark.parametrize("source_type", ["app_log", "status_page"])
def test_signal_grouped_during_triage_keeps_the_flag_open(db, db_url, source_type):
    incident_id, seen = _read_one(db)

    # "Model çalışırken" başka bir bağlantı sinyal yükler ve gruplar: kilit beklenmez.
    with connect_test_db(db_url) as other:
        _load(other, _signal("b", 1, source_type=source_type))
        group_signals(other)
    saved = save_triage_result(db, _escalated(incident_id, seen), seen)

    assert saved.triage_closed is False
    assert _flags(db) == [True]
    assert _rows(db, "SELECT count(*) FROM triage_results") == [(1,)]


def test_signal_changed_during_triage_keeps_the_flag_open(db):
    _load(db, _signal("a"))
    group_signals(db)
    (incident,) = list_pending_incidents(db)
    seen = load_incident_signals(db, incident.id)

    changed = _signal("a", kind="outage")[1]
    with db.transaction():
        update_signal(db, changed)
    group_signals(db)
    saved = save_triage_result(db, _escalated(incident.id, seen), seen)

    assert saved.triage_closed is False
    assert _flags(db) == [True]


def test_incident_removed_during_triage_still_keeps_the_history(db):
    _load(db, _signal("b", 10))
    group_signals(db)
    (incident,) = list_pending_incidents(db)
    seen = load_incident_signals(db, incident.id)

    # Daha erken bir sinyal olayın kimliğini değiştirir; eski olay silinir.
    _load(db, _signal("a"))
    group_signals(db)
    saved = save_triage_result(db, _escalated(incident.id, seen), seen)

    assert saved.triage_closed is False
    assert _flags(db) == [True]
    assert _rows(db, "SELECT incident_id FROM triage_results") == [(incident.id,)]


def test_second_result_for_the_same_incident_is_added_to_history(db):
    incident_id, seen = _read_one(db)

    first = save_triage_result(db, _escalated(incident_id, seen), seen)
    second = save_triage_result(db, _escalated(incident_id, seen), seen)

    assert (first.triage_closed, second.triage_closed) == (True, False)
    assert second.result_id > first.result_id


def test_rejected_result_leaves_the_flag_open(db):
    incident_id, seen = _read_one(db)
    broken = replace(_escalated(incident_id, seen), escalation_reason=None)

    with pytest.raises(psycopg.errors.CheckViolation):
        save_triage_result(db, broken, seen)

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _flags(db) == [True]
    assert _rows(db, "SELECT count(*) FROM triage_results") == [(0,)]


def test_failure_after_the_insert_rolls_the_result_back(db):
    incident_id, seen = _read_one(db)
    with db.transaction():
        db.execute(
            "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'refused'; END $$"
        )
        db.execute(
            "CREATE TRIGGER refuse BEFORE UPDATE ON incidents "
            "FOR EACH ROW EXECUTE FUNCTION refuse()"
        )

    with pytest.raises(psycopg.errors.RaiseException):
        save_triage_result(db, _escalated(incident_id, seen), seen)

    assert _flags(db) == [True]
    assert _rows(db, "SELECT count(*) FROM triage_results") == [(0,)]


def test_save_waits_for_the_grouping_lock_with_a_limit(db, db_url, monkeypatch):
    incident_id, seen = _read_one(db)
    monkeypatch.setattr(repository, "TRIAGE_LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (run._LOCK_ID,))
        with pytest.raises(psycopg.errors.LockNotAvailable):
            save_triage_result(db, _escalated(incident_id, seen), seen)

    assert _flags(db) == [True]
    assert _rows(db, "SELECT count(*) FROM triage_results") == [(0,)]


def test_save_refuses_an_open_transaction(db):
    incident_id, seen = _read_one(db)
    db.execute("SELECT 1")

    with pytest.raises(RuntimeError, match="idle"):
        save_triage_result(db, _escalated(incident_id, seen), seen)


def test_urgency_evidence_is_stored(db):
    incident_id, seen = _read_one(db)
    result = replace(
        _escalated(incident_id, seen),
        priority="acil",
        priority_source="phrase",
        urgency_evidence="unverified",
    )

    save_triage_result(db, result, seen)

    assert _rows(db, "SELECT urgency_evidence FROM triage_results") == [("unverified",)]


def _user_incident(conn: psycopg.Connection, **overrides) -> tuple[str, list[IncidentSignal]]:
    values = {"source_type": "support_form", "kind": "complaint", "entity": "database"}
    _load(conn, _signal("kullanıcı", 0, **{**values, **overrides}))
    group_signals(conn)
    (incident,) = list_pending_incidents(conn)
    return incident.id, load_incident_signals(conn, incident.id)


@pytest.mark.parametrize(
    ("minutes", "overrides", "found"),
    [
        (40, {}, True),
        (-60, {}, True),
        (60, {"kind": "outage", "source_type": "status_page"}, True),
        (30, {"kind": "degradation"}, True),
        (61, {}, False),
        (-61, {}, False),
        (40, {"entity": "search"}, False),
        (40, {"kind": "warning"}, False),
        (40, {"source_type": "support_form", "kind": "outage"}, False),
        (40, {"source_type": "issue_tracker"}, False),
    ],
)
def test_machine_report_in_another_incident_is_found(db, minutes, overrides, found):
    incident_id, seen = _user_incident(db)
    values = {"source_type": "app_log", "kind": "error", "entity": "database"}
    _load(db, _signal("makine", minutes, **{**values, **overrides}))
    group_signals(db)

    result = find_corroborated_elsewhere(db, incident_id, seen)

    assert result == ({seen[0].id} if found else set())
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_ungrouped_machine_report_counts_and_own_incident_does_not(db):
    incident_id, seen = _user_incident(db)
    # Henüz gruplanmamış (olay bağı yok) makine bildirimi de kanıttır.
    machine = {"source_type": "app_log", "kind": "error", "entity": "database"}
    _load(db, _signal("makine", 40, **machine))
    assert find_corroborated_elsewhere(db, incident_id, seen) == {seen[0].id}

    # Aynı olaya katılınca burada aranmaz (olay içi kanıt bellekte bakılır).
    _load(db, _signal("yakın", 5, **machine))
    with db.transaction():
        db.execute("DELETE FROM signals WHERE title = 'makine'")
    group_signals(db)
    assert find_corroborated_elsewhere(db, incident_id, seen) == set()


def test_unknown_entity_is_never_looked_up(db):
    incident_id, seen = _user_incident(db, entity="unknown")
    _load(db, _signal("makine", 40, source_type="app_log", kind="error", entity="unknown"))
    group_signals(db)

    assert find_corroborated_elsewhere(db, incident_id, seen) == set()


def test_signal_ids_must_come_from_what_was_read(db):
    incident_id, seen = _read_one(db)
    result = replace(_escalated(incident_id, seen), signal_ids=("e" * 64,))

    with pytest.raises(ValueError, match="subset"):
        save_triage_result(db, result, seen)
