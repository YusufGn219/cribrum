"""002 göçü: olay tablosu, sinyal bağı ve karantina çözülme zamanı (gerçek Postgres)."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.core.adapter import Rejected
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.store import ensure_current, insert_quarantine, insert_raw, insert_signal, migrate
from cribrum.store import migrations as migrations_module

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
INCIDENT_ID = "a" * 64
OTHER_ID = "b" * 64


def _raw(content: str) -> RawRecord:
    return RawRecord(source_id="synthetic-test", content=content, received_at=RECEIVED)


def _signal(raw: RawRecord) -> Signal:
    return Signal(
        raw_ref=raw.raw_id,
        source_id=raw.source_id,
        source_type="app_log",
        received_at=raw.received_at,
        title="Ödeme hatası",
        confidence=0.5,
        provenance=Provenance(adapter="test", adapter_version="1.0", method="deterministic"),
    )


def _incident(**overrides) -> dict:
    values = {
        "id": INCIDENT_ID,
        "first_at": RECEIVED,
        "last_at": RECEIVED + timedelta(minutes=5),
        "signal_count": 2,
        "entities": ["payments"],
        "source_types": ["app_log"],
        "kinds": ["error"],
        "needs_triage": False,
    }
    return {**values, **overrides}


def _insert_incident(conn: psycopg.Connection, **overrides) -> None:
    conn.execute(
        """
        INSERT INTO incidents (
            id, first_at, last_at, signal_count, entities, source_types, kinds, needs_triage
        ) VALUES (
            %(id)s, %(first_at)s, %(last_at)s, %(signal_count)s, %(entities)s,
            %(source_types)s, %(kinds)s, %(needs_triage)s
        )
        """,
        _incident(**overrides),
    )


def _snapshot(conn: psycopg.Connection, table: str, key: str) -> list[dict]:
    """Tablonun tüm satırları, 002'nin eklediği sütunlar çıkarılmış hâlde."""
    with conn.transaction():
        rows = conn.execute(
            f"SELECT to_jsonb(t) - 'incident_id' - 'resolved_at' FROM {table} t ORDER BY {key}"
        )
        return [row[0] for row in rows]


def _load_one_signal(conn: psycopg.Connection) -> str:
    raw = _raw("sinyal")
    with conn.transaction():
        insert_raw(conn, raw)
        signal = _signal(raw)
        insert_signal(conn, signal)
    return signal.id


def test_existing_001_data_survives_002(empty_db, monkeypatch):
    every = migrations_module.available()
    only_001 = [m for m in every if m.version == 1]
    monkeypatch.setattr(migrations_module, "available", lambda: only_001)
    assert migrate(empty_db) == ["001_initial.sql"]

    signal_raws = [_raw(f"sinyal {n}") for n in range(3)]
    rejected_raws = [_raw(f"bozuk {n}") for n in range(2)]
    with empty_db.transaction():
        for raw in signal_raws:
            insert_raw(empty_db, raw)
            insert_signal(empty_db, _signal(raw))
        for raw in rejected_raws:
            insert_raw(empty_db, raw)
            insert_quarantine(empty_db, Rejected(raw.raw_id, "parse_error", "ayrıntı", "test"))

    tables = [("raw_records", "raw_id"), ("signals", "id"), ("quarantine", "raw_id")]
    before = {table: _snapshot(empty_db, table, key) for table, key in tables}

    up_to_002 = [m for m in every if m.version <= 2]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_002)
    assert migrate(empty_db) == ["002_incidents.sql"]
    ensure_current(empty_db)
    assert empty_db.info.transaction_status == TransactionStatus.IDLE

    after = {table: _snapshot(empty_db, table, key) for table, key in tables}
    assert after == before
    assert [len(after[t]) for t in ("raw_records", "signals", "quarantine")] == [5, 3, 2]
    with empty_db.transaction():
        assert empty_db.execute(
            "SELECT count(*) FROM signals WHERE incident_id IS NULL"
        ).fetchone() == (3,)
        assert empty_db.execute(
            "SELECT count(*) FROM quarantine WHERE resolved_at IS NULL"
        ).fetchone() == (2,)
        assert empty_db.execute("SELECT count(*) FROM incidents").fetchone() == (0,)


def test_valid_incident_is_stored_with_bookkeeping(db):
    with db.transaction():
        _insert_incident(db, kinds=[], needs_triage=True, signal_count=1, last_at=RECEIVED)
        row = db.execute(
            "SELECT kinds, needs_triage, grouped_at IS NOT NULL FROM incidents"
        ).fetchone()
    assert row == ([], True, True)


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": "A" * 64},
        {"id": "a" * 63},
        {"first_at": None},
        {"last_at": None},
        {"last_at": RECEIVED - timedelta(seconds=1)},
        {"signal_count": 0},
        {"signal_count": None},
        {"entities": []},
        {"entities": None},
        {"entities": ["payments", None]},
        {"source_types": []},
        {"source_types": None},
        {"source_types": [None]},
        {"kinds": None},
        {"kinds": ["error", None]},
        {"needs_triage": None},
    ],
    ids=lambda o: ",".join(f"{k}={v!r}"[:40] for k, v in o.items()),
)
def test_invalid_incident_is_rejected(db, overrides):
    violations = (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)
    with pytest.raises(violations), db.transaction():
        _insert_incident(db, **overrides)

    with db.transaction():
        assert db.execute("SELECT count(*) FROM incidents").fetchone() == (0,)


def test_signal_cannot_point_to_a_missing_incident(db):
    signal_id = _load_one_signal(db)

    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        db.execute("UPDATE signals SET incident_id = %s WHERE id = %s", (OTHER_ID, signal_id))


def test_rebuild_deletes_incidents_but_keeps_signals(db):
    signal_id = _load_one_signal(db)
    with db.transaction():
        _insert_incident(db)
        db.execute("UPDATE signals SET incident_id = %s WHERE id = %s", (INCIDENT_ID, signal_id))

    # Tam yeniden kurulum: eski olaylar silinir, yenileri yazılır, sinyaller yeniden bağlanır.
    with db.transaction():
        db.execute("DELETE FROM incidents")
        assert db.execute("SELECT incident_id FROM signals").fetchall() == [(None,)]
        _insert_incident(db, id=OTHER_ID)
        db.execute("UPDATE signals SET incident_id = %s WHERE id = %s", (OTHER_ID, signal_id))

    with db.transaction():
        assert db.execute("SELECT id, incident_id FROM signals").fetchall() == [
            (signal_id, OTHER_ID)
        ]
        assert db.execute("SELECT id FROM incidents").fetchall() == [(OTHER_ID,)]


def test_signal_incident_id_is_indexed(db):
    with db.transaction():
        row = db.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'signals_incident_id_idx'"
        ).fetchone()
    assert row is not None and "(incident_id)" in row[0]


def test_resolved_quarantine_row_is_kept_and_stamped(db):
    raw = _raw("bozuk")
    with db.transaction():
        insert_raw(db, raw)
        insert_quarantine(db, Rejected(raw.raw_id, "parse_error", "ayrıntı", "test"))
        assert db.execute("SELECT resolved_at FROM quarantine").fetchone() == (None,)

    with db.transaction():
        db.execute("UPDATE quarantine SET resolved_at = now() WHERE raw_id = %s", (raw.raw_id,))

    with db.transaction():
        row = db.execute(
            "SELECT raw_id, reason, resolved_at >= stored_at FROM quarantine"
        ).fetchone()
    assert row == (raw.raw_id, "parse_error", True)


def test_resolved_at_before_stored_at_is_rejected(db):
    raw = _raw("bozuk")
    with db.transaction():
        insert_raw(db, raw)
        insert_quarantine(db, Rejected(raw.raw_id, "no_adapter", "x"))

    expected = pytest.raises(psycopg.errors.CheckViolation, match="quarantine_resolved_after")
    with expected, db.transaction():
        db.execute("UPDATE quarantine SET resolved_at = stored_at - interval '1 second'")
