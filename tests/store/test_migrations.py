"""Şema göçleri: gerçek Postgres üzerinde."""

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.store import SchemaOutdatedError, ensure_current, migrate, pending
from cribrum.store import migrations as migrations_module
from cribrum.store.migrations import Migration, available
from db_support import connect_test_db

ALL = [m.name for m in available()]


def test_known_migrations_are_in_order():
    assert ALL == [
        "001_initial.sql",
        "002_incidents.sql",
        "003_triage_results.sql",
        "004_feedback.sql",
        "005_work_claims.sql",
        "006_incremental_grouping.sql",
        "007_model_urgent.sql",
        "008_model_urgent_escalation.sql",
        "009_urgent_check_without_card.sql",
    ]


def _tables(conn: psycopg.Connection) -> set[str]:
    with conn.transaction():
        rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        return {row[0] for row in rows}


@pytest.mark.parametrize("autocommit", [False, True])
def test_migrate_is_durable_and_leaves_the_connection_idle(empty_db, db_url, autocommit):
    empty_db.autocommit = autocommit

    assert [m.name for m in pending(empty_db)] == ALL
    assert empty_db.info.transaction_status == TransactionStatus.IDLE
    assert migrate(empty_db) == ALL
    assert empty_db.info.transaction_status == TransactionStatus.IDLE

    # Commit çağrılmadan kapatılır: göçler yine de kalıcı olmalı.
    empty_db.close()
    with connect_test_db(db_url) as other:
        ensure_current(other)
        assert other.info.transaction_status == TransactionStatus.IDLE
        expected = {"raw_records", "signals", "quarantine", "incidents", "schema_migrations"}
        later = {"triage_results", "triage_feedback", "quarantine_claims", "triage_claims"}
        assert expected | later <= _tables(other)


def test_second_migrate_does_nothing(db):
    assert migrate(db) == []
    assert pending(db) == []


def test_migrate_refuses_an_open_transaction(empty_db):
    empty_db.execute("SELECT 1")  # örtük işlem açar

    with pytest.raises(RuntimeError, match="idle connection"):
        migrate(empty_db)


def test_migrate_refuses_to_run_inside_a_transaction_block(empty_db):
    empty_db.autocommit = True

    with empty_db.transaction(), pytest.raises(RuntimeError, match="idle connection"):
        migrate(empty_db)


def test_unmigrated_database_is_rejected_and_not_migrated_silently(empty_db):
    with pytest.raises(SchemaOutdatedError, match="001_initial.sql, 002_incidents.sql"):
        ensure_current(empty_db)

    assert empty_db.info.transaction_status == TransactionStatus.IDLE
    assert _tables(empty_db) == set()


def test_database_newer_than_the_code_is_rejected(db):
    with db.transaction():
        db.execute("INSERT INTO schema_migrations (version, name) VALUES (999, '999_x.sql')")

    with pytest.raises(SchemaOutdatedError, match="999"):
        ensure_current(db)


def test_failing_migration_leaves_nothing_behind(empty_db, monkeypatch):
    broken = [
        Migration(1, "001_ok.sql", "CREATE TABLE first (id int)"),
        Migration(2, "002_broken.sql", "CREATE TABLE second (id int); SELECT no_such_column"),
    ]
    monkeypatch.setattr(migrations_module, "available", lambda: broken)

    with pytest.raises(psycopg.errors.UndefinedColumn):
        migrate(empty_db)

    assert empty_db.info.transaction_status == TransactionStatus.IDLE
    assert _tables(empty_db) == set()


def test_a_held_lock_ends_in_an_error_instead_of_waiting_forever(empty_db, db_url, monkeypatch):
    assert migrations_module.LOCK_TIMEOUT_MS == 10_000
    monkeypatch.setattr(migrations_module, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        # Sınır çalışmazsa sunucu bu oturumu kapatır: test asılı kalmaz, düşer.
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (migrations_module._LOCK_ID,))
        with pytest.raises(psycopg.errors.LockNotAvailable):
            migrate(empty_db)

    assert empty_db.info.transaction_status == TransactionStatus.IDLE
    assert _tables(empty_db) == set()
    with empty_db.transaction():
        assert empty_db.execute("SHOW lock_timeout").fetchone() == ("0",)


def test_a_held_table_lock_ends_in_an_error_and_leaves_nothing(db, db_url, monkeypatch):
    """Şema değiştiren kilit, tabloyu tutan bir oturumu süresiz beklemez."""
    every = migrations_module.available()
    extra = Migration(999, "999_x.sql", "ALTER TABLE quarantine ADD COLUMN x int")
    monkeypatch.setattr(migrations_module, "available", lambda: [*every, extra])
    monkeypatch.setattr(migrations_module, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT 1 FROM quarantine")  # işlem açık kalır, tablo kilidi tutulur
        with pytest.raises(psycopg.errors.LockNotAvailable):
            migrate(db)

    assert [m.name for m in pending(db)] == ["999_x.sql"]


def test_badly_named_migration_file_is_an_error(tmp_path, monkeypatch):
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "2_forgotten.sql").write_text("SELECT 1", encoding="utf-8")
    monkeypatch.setattr(migrations_module, "files", lambda _package: tmp_path)

    with pytest.raises(RuntimeError, match="2_forgotten.sql"):
        available()
