"""006 göçü: var olan sinyaller gruplanmayı bekler gelir; geri alma (gerçek Postgres)."""

from cribrum.store import ensure_current, insert_raw, migrate
from cribrum.store import migrations as migrations_module


def test_existing_signals_wait_for_one_recomputation(empty_db, monkeypatch):
    from test_migration_005 import RECEIVED

    from cribrum.core.schema import RawRecord

    every = migrations_module.available()
    monkeypatch.setattr(
        migrations_module, "available", lambda: [m for m in every if m.version <= 5]
    )
    migrate(empty_db)
    raw = RawRecord(source_id="synthetic-test", content="eski", received_at=RECEIVED)
    with empty_db.transaction():
        insert_raw(empty_db, raw)
        empty_db.execute(
            """
            INSERT INTO signals (id, raw_ref, source_id, source_type, received_at, entity, kind,
                                 title, body, truncated, attributes, confidence, provenance)
            VALUES (%s, %s, 'synthetic-test', 'app_log', %s, 'payment', 'error', 'eski', '',
                    false, '{}', 1.0,
                    '{"adapter": "t", "adapter_version": "1.0", "method": "deterministic"}')
            """,
            ("c" * 64, raw.raw_id, RECEIVED),
        )
    up_to_006 = [m for m in every if m.version <= 6]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_006)

    assert migrate(empty_db) == ["006_incremental_grouping.sql"]
    ensure_current(empty_db)
    with empty_db.transaction():
        assert empty_db.execute("SELECT needs_grouping FROM signals").fetchall() == [(True,)]


def test_documented_rollback_works_and_006_can_be_applied_again(db):
    sql = next(m.sql for m in migrations_module.available() if m.version == 6)
    lines = sql[sql.index("--   BEGIN;") :].splitlines()
    statements = [line.removeprefix("--").strip() for line in lines]
    assert statements[-1] == "COMMIT;"

    db.autocommit = True
    for statement in statements:
        db.execute(statement)

    for name in ("signals_needs_grouping_idx", "incidents_last_at_idx"):
        assert db.execute("SELECT to_regclass(%s)", (name,)).fetchone() == (None,)
    assert db.execute("SELECT to_regclass('signals_dedup_key_idx')").fetchone() != (None,)
    assert migrate(db) == ["006_incremental_grouping.sql"]
    ensure_current(db)
