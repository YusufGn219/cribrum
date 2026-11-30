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
        assert expected | {"triage_results", "triage_feedback"} <= _tables(other)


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


def test_badly_named_migration_file_is_an_error(tmp_path, monkeypatch):
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "2_forgotten.sql").write_text("SELECT 1", encoding="utf-8")
    monkeypatch.setattr(migrations_module, "files", lambda _package: tmp_path)

    with pytest.raises(RuntimeError, match="2_forgotten.sql"):
        available()
