"""004 göçü: geri bildirim tablosu, tutarlılık kısıtları ve karantina dizini (gerçek Postgres)."""

from datetime import UTC, datetime

import psycopg
import pytest

from cribrum.core.adapter import Rejected
from cribrum.core.schema import RawRecord
from cribrum.store import ensure_current, insert_quarantine, insert_raw, migrate
from cribrum.store import migrations as migrations_module

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
INCIDENT_ID = "a" * 64

APPROVED = {
    "verdict": "approved",
    "correct_runbook_id": None,
    "no_runbook_fits": False,
    "correct_priority": None,
}


def _result(conn: psycopg.Connection) -> int:
    """Model çağrılmadan yükseltilmiş, en kısa geçerli triyaj sonucu."""
    row = conn.execute(
        """
        INSERT INTO triage_results (incident_id, signal_ids, cited_signal_ids, status,
            escalation_reason, pack_method, pack_scores, candidates, attempts)
        VALUES (%s, '{s1}', '{}', 'escalated', 'no_procedure', 'none', '{}', '[]', 0)
        RETURNING id
        """,
        (INCIDENT_ID,),
    ).fetchone()
    return row[0]


def _insert(conn: psycopg.Connection, result_id: int, **overrides) -> None:
    values = {**APPROVED, "triage_result_id": result_id, **overrides}
    columns = ", ".join(values)
    placeholders = ", ".join(f"%({name})s" for name in values)
    conn.execute(f"INSERT INTO triage_feedback ({columns}) VALUES ({placeholders})", values)


def _count(conn: psycopg.Connection) -> int:
    with conn.transaction():
        return conn.execute("SELECT count(*) FROM triage_feedback").fetchone()[0]


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"verdict": "corrected", "correct_runbook_id": "PAY-01"},
        {"verdict": "corrected", "correct_runbook_id": "DB-123"},
        {"verdict": "corrected", "no_runbook_fits": True},
        {"verdict": "corrected", "correct_priority": "acil"},
        {"verdict": "corrected", "correct_runbook_id": "PAY-01", "correct_priority": "bilgi"},
        {"verdict": "corrected", "no_runbook_fits": True, "correct_priority": "izle"},
    ],
)
def test_consistent_feedback_is_accepted(db, overrides):
    with db.transaction():
        _insert(db, _result(db), **overrides)

    assert _count(db) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        # Onayda düzeltme olmaz.
        {"correct_runbook_id": "PAY-01"},
        {"no_runbook_fits": True},
        {"correct_priority": "acil"},
        # Düzeltmede en az bir düzeltme olur.
        {"verdict": "corrected"},
        # Kart ile "hiçbir kart uymuyor" birlikte olmaz.
        {"verdict": "corrected", "correct_runbook_id": "PAY-01", "no_runbook_fits": True},
        {"verdict": "ok"},
        {"verdict": None},
        {"verdict": "corrected", "correct_priority": "yuksek"},
        {"verdict": "corrected", "correct_runbook_id": ""},
        {"verdict": "corrected", "correct_runbook_id": "pay-01"},
        {"verdict": "corrected", "correct_runbook_id": "PAY-1"},
        {"verdict": "corrected", "correct_runbook_id": "PAY-01 "},
        {"verdict": "corrected", "correct_runbook_id": "PAY-01", "no_runbook_fits": None},
    ],
)
def test_inconsistent_feedback_is_rejected(db, overrides):
    violations = (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)
    with db.transaction():
        result_id = _result(db)
    with pytest.raises(violations), db.transaction():
        _insert(db, result_id, **overrides)

    assert _count(db) == 0


def test_feedback_needs_an_existing_result(db):
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        _insert(db, 999)


def test_new_feedback_keeps_the_old_one_and_the_result_cannot_be_deleted(db):
    with db.transaction():
        result_id = _result(db)
        _insert(db, result_id)
        _insert(db, result_id, verdict="corrected", correct_priority="acil")

    with db.transaction():
        rows = db.execute(
            "SELECT verdict, correct_priority FROM triage_feedback ORDER BY id"
        ).fetchall()
    assert rows == [("approved", None), ("corrected", "acil")]

    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        db.execute("DELETE FROM triage_results")


def test_unresolved_quarantine_index_is_partial(db):
    with db.transaction():
        (definition,) = db.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'quarantine_unresolved_idx'"
        ).fetchone()
    assert "(stored_at, raw_id)" in definition
    assert "WHERE (resolved_at IS NULL)" in definition


def test_existing_data_survives_004(empty_db, monkeypatch):
    every = migrations_module.available()
    up_to_003 = [m for m in every if m.version <= 3]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_003)
    migrate(empty_db)

    raw = RawRecord(source_id="synthetic-test", content="bozuk", received_at=RECEIVED)
    with empty_db.transaction():
        insert_raw(empty_db, raw)
        insert_quarantine(empty_db, Rejected(raw.raw_id, "parse_error", "ayrıştırılamadı"))
        _result(empty_db)

    def snapshot() -> list:
        with empty_db.transaction():
            return [
                empty_db.execute(
                    f"SELECT xmin::text, to_jsonb(t) FROM {table} t ORDER BY 2"
                ).fetchall()
                for table in ("raw_records", "quarantine", "triage_results")
            ]

    before = snapshot()
    up_to_004 = [m for m in every if m.version <= 4]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_004)

    assert migrate(empty_db) == ["004_feedback.sql"]
    ensure_current(empty_db)
    assert snapshot() == before
    assert _count(empty_db) == 0


def test_documented_rollback_works_and_004_can_be_applied_again(db):
    sql = next(m.sql for m in migrations_module.available() if m.version == 4)
    lines = sql[sql.index("--   BEGIN;") :].splitlines()
    statements = [line.removeprefix("--").strip() for line in lines]
    assert statements[-1] == "COMMIT;"

    db.autocommit = True
    for statement in statements:
        db.execute(statement)

    assert db.execute("SELECT to_regclass('triage_feedback')").fetchone() == (None,)
    assert db.execute("SELECT to_regclass('quarantine_unresolved_idx')").fetchone() == (None,)
    assert db.execute("SELECT to_regclass('triage_results')").fetchone() != (None,)
    assert migrate(db) == ["004_feedback.sql"]
    ensure_current(db)
