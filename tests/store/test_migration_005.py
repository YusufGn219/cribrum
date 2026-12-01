"""005 göçü: sahiplenme tabloları, tutarlılık kısıtları, dizin ve geri alma (gerçek Postgres)."""

from datetime import UTC, datetime

import psycopg
import pytest

from cribrum.core.adapter import Rejected
from cribrum.core.schema import RawRecord
from cribrum.store import ensure_current, insert_quarantine, insert_raw, migrate
from cribrum.store import migrations as migrations_module

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
INCIDENT_ID = "a" * 64
LEASED = {
    "claimed_by": "w",
    "claim_token": "00000000-0000-0000-0000-000000000001",
    "claimed_at": datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
    "lease_until": datetime(2026, 12, 1, 10, 5, tzinfo=UTC),
}


def _quarantined(conn: psycopg.Connection) -> str:
    raw = RawRecord(source_id="synthetic-test", content="bozuk", received_at=RECEIVED)
    insert_raw(conn, raw)
    insert_quarantine(conn, Rejected(raw.raw_id, "parse_error", "ayrıştırılamadı"))
    return raw.raw_id


def _insert(conn: psycopg.Connection, table: str, values: dict) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join(f"%({name})s" for name in values)
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", values)


def _key(conn: psycopg.Connection, table: str) -> dict:
    if table == "quarantine_claims":
        return {"raw_id": _quarantined(conn)}
    return {"incident_id": INCIDENT_ID, "incident_grouped_at": RECEIVED}


TABLES = ["quarantine_claims", "triage_claims"]


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    "values",
    [
        {},
        LEASED,
        {"attempts": 3, "last_error": "invalid_output", "retry_at": RECEIVED},
        {"attempts": 5, "last_error": "unreadable", "gave_up_at": RECEIVED},
    ],
)
def test_consistent_claims_are_accepted(db, table, values):
    with db.transaction():
        _insert(db, table, {**_key(db, table), **values})


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    "values",
    [
        # Sahiplenme alanları birlikte dolu ya da birlikte boştur.
        {"claimed_by": "w"},
        {**LEASED, "claim_token": None},
        {**LEASED, "lease_until": None},
        {**LEASED, "claimed_at": None},
        # Süre sahiplenmeden sonra biter.
        {**LEASED, "lease_until": LEASED["claimed_at"]},
        {**LEASED, "claimed_by": ""},
        {**LEASED, "claimed_by": "w" * 201},
        {"attempts": -1},
        {"attempts": None},
        {"last_error": ""},
        {"last_error": "x" * 201},
        # Vazgeçmenin nedeni yazılıdır.
        {"gave_up_at": RECEIVED},
    ],
)
def test_inconsistent_claims_are_rejected(db, table, values):
    violations = (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)
    with pytest.raises(violations), db.transaction():
        _insert(db, table, {**_key(db, table), **values})


def test_quarantine_claim_needs_a_quarantine_row(db):
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        _insert(db, "quarantine_claims", {"raw_id": "b" * 64})


def test_triage_claim_survives_without_an_incident_and_checks_the_id(db):
    with db.transaction():
        _insert(db, "triage_claims", _key(db, "triage_claims"))  # olay yok: yabancı anahtar değil
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _insert(db, "triage_claims", {"incident_id": "kısa", "incident_grouped_at": RECEIVED})


def test_pending_incident_index_is_partial(db):
    with db.transaction():
        (definition,) = db.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'incidents_pending_idx'"
        ).fetchone()
    assert "(first_at, id)" in definition
    assert "WHERE needs_triage" in definition


def test_existing_data_survives_005(empty_db, monkeypatch):
    every = [m for m in migrations_module.available() if m.version <= 5]
    up_to_004 = [m for m in every if m.version <= 4]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_004)
    migrate(empty_db)
    with empty_db.transaction():
        _quarantined(empty_db)
        empty_db.execute(
            """
            INSERT INTO incidents (id, first_at, last_at, signal_count, entities, source_types,
                                   kinds, needs_triage)
            VALUES (%s, %s, %s, 1, '{payment}', '{app_log}', '{error}', true)
            """,
            (INCIDENT_ID, RECEIVED, RECEIVED),
        )

    def snapshot() -> list:
        with empty_db.transaction():
            return [
                empty_db.execute(f"SELECT xmin::text, to_jsonb(t) FROM {table} t").fetchall()
                for table in ("raw_records", "quarantine", "incidents")
            ]

    before = snapshot()
    monkeypatch.setattr(migrations_module, "available", lambda: every)

    assert migrate(empty_db) == ["005_work_claims.sql"]
    ensure_current(empty_db)
    assert snapshot() == before
    with empty_db.transaction():
        counts = empty_db.execute(
            "SELECT (SELECT count(*) FROM quarantine_claims), (SELECT count(*) FROM triage_claims)"
        ).fetchone()
    assert counts == (0, 0)


def test_documented_rollback_works_and_005_can_be_applied_again(db):
    sql = next(m.sql for m in migrations_module.available() if m.version == 5)
    lines = sql[sql.index("--   BEGIN;") :].splitlines()
    statements = [line.removeprefix("--").strip() for line in lines]
    assert statements[-1] == "COMMIT;"

    db.autocommit = True
    for statement in statements:
        db.execute(statement)

    for name in ("quarantine_claims", "triage_claims", "incidents_pending_idx"):
        assert db.execute("SELECT to_regclass(%s)", (name,)).fetchone() == (None,)
    assert db.execute("SELECT to_regclass('incidents')").fetchone() != (None,)
    assert migrate(db) == ["005_work_claims.sql"]
    ensure_current(db)
