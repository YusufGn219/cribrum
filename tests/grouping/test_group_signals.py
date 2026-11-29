"""Gruplama koşusu: gerçek Postgres üzerinde."""

import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.core.schema import Provenance, RawRecord, Signal, stable_hash
from cribrum.grouping import GroupingReport, group_signals, run
from cribrum.store import insert_raw, insert_signal
from db_support import connect_test_db

START = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _signal(name: str, minutes: float = 0, **overrides) -> tuple[RawRecord, Signal]:
    raw = RawRecord(source_id="synthetic-test", content=name, received_at=START)
    values = {
        "raw_ref": raw.raw_id,
        "source_id": raw.source_id,
        "source_type": "app_log",
        "received_at": raw.received_at,
        "occurred_at": START + timedelta(minutes=minutes),
        "entity": "payment",
        "kind": "error",
        "title": name,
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


def _state(conn: psycopg.Connection) -> tuple[list, list]:
    """Satır sürümü (`xmin`) dahil: yeniden yazılan satır da fark edilir."""
    return (
        _rows(conn, "SELECT xmin::text, to_jsonb(t) FROM incidents t ORDER BY id"),
        _rows(conn, "SELECT xmin::text, id, incident_id FROM signals ORDER BY id"),
    )


def _incident_of(conn: psycopg.Connection) -> dict[str, str]:
    return dict(_rows(conn, "SELECT title, incident_id FROM signals"))


def _clear_triage(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute("UPDATE incidents SET needs_triage = false")


def test_empty_database(db):
    assert group_signals(db) == GroupingReport(0, 0, 0, 0, 0, 0)
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_incidents_are_written_and_committed(db, db_url):
    pairs = [
        _signal("a"),
        _signal("b", 15, source_type="support_form", kind="complaint"),
        _signal("c", 100, entity="unknown", kind="unknown"),
    ]
    _load(db, *pairs)

    report = group_signals(db)

    assert report == GroupingReport(
        signals=3, incidents=2, new=2, updated=0, removed=0, needs_triage=2
    )
    with connect_test_db(db_url) as other:
        rows = _rows(
            other,
            "SELECT id, first_at, last_at, signal_count, entities, source_types, kinds, "
            "needs_triage FROM incidents ORDER BY first_at",
        )
        links = _incident_of(other)
    first = stable_hash("incident/v1", pairs[0][1].id)
    third = stable_hash("incident/v1", pairs[2][1].id)
    later = START + timedelta(minutes=15)
    alone = START + timedelta(minutes=100)
    assert rows == [
        (
            first,
            START,
            later,
            2,
            ["payment"],
            ["app_log", "support_form"],
            ["complaint", "error"],
            True,
        ),
        (third, alone, alone, 1, ["unknown"], ["app_log"], [], True),
    ]
    assert links == {"a": first, "b": first, "c": third}


def test_received_at_is_used_when_the_event_time_is_unknown(db):
    _load(db, _signal("a", occurred_at=None))

    group_signals(db)

    assert _rows(db, "SELECT first_at, last_at FROM incidents") == [(START, START)]


def test_second_run_changes_nothing(db):
    _load(db, _signal("a"), _signal("b", 5), _signal("c", 60, entity="search"))
    group_signals(db)
    _clear_triage(db)
    before = _state(db)
    with db.transaction():
        db.execute("SET timezone = 'America/New_York'")

    report = group_signals(db)

    assert report == GroupingReport(
        signals=3, incidents=2, new=0, updated=0, removed=0, needs_triage=0
    )
    with db.transaction():
        db.execute("SET timezone = 'UTC'")
    after = _state(db)
    assert after[1] == before[1]
    assert [row[0] for row in after[0]] == [row[0] for row in before[0]]


def test_merge_keeps_the_first_incident_and_removes_the_other(db):
    _load(db, _signal("a", dedup_key="k"), _signal("b", 30))
    assert group_signals(db).incidents == 2
    old = _incident_of(db)
    _clear_triage(db)

    # İkinci olayın zamanında gelen, birincinin anahtarını taşıyan sinyal ikisini birleştirir.
    _load(db, _signal("c", 31, dedup_key="k"))
    report = group_signals(db)

    assert (report.incidents, report.new, report.updated, report.removed) == (1, 0, 1, 1)
    assert set(_incident_of(db).values()) == {old["a"]}
    # Yeni kaynak türü ya da tür yok: hayatta kalan olayın değeri korunur.
    assert _rows(db, "SELECT id, signal_count, needs_triage FROM incidents") == [
        (old["a"], 3, False)
    ]


def test_merge_does_not_lose_the_triage_flag_of_the_absorbed_incident(db):
    _load(db, _signal("a", dedup_key="k"), _signal("b", 30))
    group_signals(db)
    old = _incident_of(db)
    _clear_triage(db)
    with db.transaction():
        db.execute("UPDATE incidents SET needs_triage = true WHERE id = %s", (old["b"],))

    # Yeni kaynak türü ya da tür yok: bayrak yalnız yok olan olaydan gelebilir.
    _load(db, _signal("c", 31, dedup_key="k"))
    report = group_signals(db)

    assert (report.removed, report.needs_triage) == (1, 1)
    assert _rows(db, "SELECT id, needs_triage FROM incidents") == [(old["a"], True)]
    before = _state(db)
    again = group_signals(db)
    assert (again.new, again.updated, again.removed, again.needs_triage) == (0, 0, 0, 1)
    assert _state(db) == before


def test_new_information_reopens_triage(db):
    _load(db, _signal("a"), _signal("quiet", entity="search"))
    group_signals(db)
    _clear_triage(db)
    incident_of = _incident_of(db)

    _load(db, _signal("b", 1, source_type="status_page"))
    report = group_signals(db)

    assert (report.updated, report.needs_triage) == (1, 1)
    flags = dict(_rows(db, "SELECT id, needs_triage FROM incidents"))
    assert flags == {incident_of["a"]: True, incident_of["quiet"]: False}


def test_earlier_signal_arriving_later_gives_a_new_incident_id(db):
    _load(db, _signal("b", 10))
    group_signals(db)
    old = _incident_of(db)["b"]

    _load(db, _signal("a"))
    report = group_signals(db)

    assert (report.new, report.removed, report.needs_triage) == (1, 1, 1)
    assert set(_incident_of(db).values()) != {old}


def test_load_order_does_not_change_the_result(db, db_url):
    pairs = [
        _signal("a", dedup_key="k"),
        _signal("b", 20),
        _signal("c", 30),
        _signal("d", 40, entity="unknown", dedup_key="k"),
        _signal("e", 200),
    ]
    query = "SELECT id, signal_count, first_at, last_at FROM incidents ORDER BY id"

    for pair in pairs:
        _load(db, pair)
        group_signals(db)
    one_by_one = (_rows(db, query), _incident_of(db))

    with db.transaction():
        db.execute("DELETE FROM signals")
        db.execute("DELETE FROM raw_records")
        db.execute("DELETE FROM incidents")
    for pair in reversed(pairs):
        _load(db, pair)
        group_signals(db)

    assert (_rows(db, query), _incident_of(db)) == one_by_one


def test_failure_rolls_back_and_is_not_swallowed(db, monkeypatch):
    _load(db, _signal("a"))
    group_signals(db)
    _load(db, _signal("b", 60))
    before = _state(db)

    def failing(conn, links):
        conn.execute("SELECT * FROM no_such_table")

    monkeypatch.setattr(run, "link_signals", failing)

    with pytest.raises(psycopg.errors.UndefinedTable):
        group_signals(db)

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _state(db) == before


def test_waits_for_the_grouping_lock_and_reads_after_getting_it(db, db_url):
    _load(db, _signal("a"))
    done = threading.Event()
    reports: list[GroupingReport] = []
    waiting = (
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )

    def group_in_background() -> None:
        with connect_test_db(db_url) as conn:
            reports.append(group_signals(conn))
        done.set()

    with connect_test_db(db_url) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (run._LOCK_ID,))
        worker = threading.Thread(target=group_in_background)
        worker.start()
        # Koşunun gerçekten kilitte beklediği görülmeden satır eklenmez.
        for _ in range(100):
            if _rows(db, waiting) == [(1,)] or done.wait(0.05):
                break
        assert _rows(db, waiting) == [(1,)]
        _load(db, _signal("b", 60))
        assert not done.is_set()
        holder.rollback()
    worker.join(timeout=10)

    assert done.is_set()
    assert [(r.signals, r.incidents) for r in reports] == [(2, 2)]


def test_a_held_lock_ends_in_an_error_instead_of_waiting_forever(db, db_url, monkeypatch):
    assert run.LOCK_TIMEOUT_MS == 30_000
    _load(db, _signal("a"))
    before = _state(db)
    monkeypatch.setattr(run, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        # Sınır çalışmazsa sunucu bu oturumu kapatır: test asılı kalmaz, düşer.
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (run._LOCK_ID,))
        with pytest.raises(psycopg.errors.LockNotAvailable):
            group_signals(db)

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _state(db) == before
    # Ayar yalnız o işlem içindir.
    assert _rows(db, "SHOW lock_timeout") == [("0",)]


def test_refuses_a_connection_with_an_open_transaction(db):
    db.execute("SELECT 1")

    with pytest.raises(RuntimeError, match="idle"):
        group_signals(db)
