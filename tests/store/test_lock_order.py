"""Yeniden işleme ile gruplama aynı kilitle sıraya girer (gerçek Postgres).

İkisi de sinyal satırlarını kilitler (gruplama olay bağını, yeniden işleme eski sürüm
sinyalleri), ama farklı sırayla: aynı anda çalışırlarsa kilitlenme (deadlock) olabilirdi.
"""

import threading
import time
from datetime import UTC, datetime

import psycopg
import pytest

from cribrum.core.adapter import Rejected
from cribrum.core.schema import RawRecord
from cribrum.grouping import run
from cribrum.ingest import reprocess as reprocess_module
from cribrum.ingest import reprocess_records
from cribrum.store import insert_quarantine, insert_raw, lock_outdated_signals
from db_support import connect_test_db

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
WAITING = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"


def _quarantine(conn: psycopg.Connection) -> None:
    raw = RawRecord(source_id="synthetic-test", content="a", received_at=RECEIVED)
    with conn.transaction():
        insert_raw(conn, raw)
        insert_quarantine(conn, Rejected(raw.raw_id, "no_adapter", "tanınmadı"))


def test_reprocess_waits_for_a_running_grouping_and_then_runs(db, db_url):
    _quarantine(db)
    outcome: list = []

    def reprocess() -> None:
        try:
            outcome.append(reprocess_records(db, []))
        except Exception as exc:  # ana iş parçacığında görülür
            outcome.append(exc)

    with connect_test_db(db_url) as holder, connect_test_db(db_url, autocommit=True) as watch:
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (run._LOCK_ID,))
        worker = threading.Thread(target=reprocess)
        worker.start()
        for _ in range(50):
            if watch.execute(WAITING).fetchone() == (1,):
                break
            time.sleep(0.1)
        assert watch.execute(WAITING).fetchone() == (1,)
        assert worker.is_alive()
        holder.commit()
        worker.join(timeout=10)

    (report,) = outcome
    assert report.quarantine_checked == 1


def test_reprocess_gives_up_on_a_long_grouping_with_a_lock_timeout(db, db_url, monkeypatch):
    _quarantine(db)
    monkeypatch.setattr(reprocess_module, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (run._LOCK_ID,))
        with pytest.raises(psycopg.errors.LockNotAvailable):
            reprocess_records(db, [])


def test_grouping_waits_for_reprocess_locking_signals(db, db_url, monkeypatch):
    monkeypatch.setattr(run, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        lock_outdated_signals(holder, [])
        with pytest.raises(psycopg.errors.LockNotAvailable):
            run.group_signals(db)
