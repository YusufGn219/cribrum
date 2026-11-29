"""Yeniden işleme: sahte adaptör ve sürümlerle, gerçek Postgres üzerinde."""

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg import sql
from psycopg.pq import TransactionStatus

from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.grouping import group_signals
from cribrum.ingest import (
    RawIdMismatchError,
    ReprocessFailure,
    ReprocessReport,
    ingest_file,
    reprocess,
    reprocess_records,
)
from cribrum.store import RowCounts, count_rows, insert_raw, insert_signal
from db_support import connect_test_db

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


class FakeAdapter(Adapter):
    """`fake:<ad>` biçimli kayıtları çevirir; `broken` adlı kayıtları reddeder."""

    name = "fake"

    def __init__(self, version: str = "1.0", broken: tuple[str, ...] = (), body: str = "") -> None:
        self.version = version
        self.broken = broken
        self.body = body

    def detect(self, raw: RawRecord) -> bool:
        return raw.content.startswith("fake:")

    def parse(self, raw: RawRecord) -> Signal:
        word = raw.content.removeprefix("fake:").strip()
        if word in self.broken:
            raise ParseError(f"gizli-ayrinti {word}")
        return self.build_signal(
            raw,
            source_type="app_log",
            title=f"{word} v{self.version}",
            body=self.body,
            entity="payment",
        )


def _ingest(conn, tmp_path, adapter: Adapter, *words: str):
    path = tmp_path / "fake.jsonl"
    path.write_text("".join(f"fake:{word}\n" for word in words), encoding="utf-8")
    return ingest_file(conn, path, "synthetic-test", [adapter])


def _rows(conn: psycopg.Connection, query: str) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query).fetchall()


def _state(conn: psycopg.Connection) -> list[list[tuple]]:
    """Satır sürümü (`xmin`) dahil: aynı değerle yeniden yazım da fark edilir."""
    return [
        _rows(conn, f"SELECT xmin::text, to_jsonb(t) FROM {table} t ORDER BY {key}")
        for table, key in (("raw_records", "raw_id"), ("signals", "id"), ("quarantine", "raw_id"))
    ]


def test_quarantined_record_resolves_after_an_adapter_fix_and_the_row_is_kept(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter(broken=("a", "b")), "a", "b")
    quarantine_before = _rows(
        db, "SELECT raw_id, reason, detail, adapter, stored_at FROM quarantine ORDER BY raw_id"
    )
    raw_before = _state(db)[0]

    report = reprocess_records(db, [FakeAdapter("1.1")])

    assert report == ReprocessReport(2, 2, 0, 0, ())
    assert db.info.transaction_status == TransactionStatus.IDLE
    assert count_rows(db) == RowCounts(raw_records=2, signals=2, quarantine=2)
    assert _rows(db, "SELECT title FROM signals ORDER BY title") == [("a v1.1",), ("b v1.1",)]
    assert (
        _rows(
            db, "SELECT raw_id, reason, detail, adapter, stored_at FROM quarantine ORDER BY raw_id"
        )
        == quarantine_before
    )
    assert _rows(db, "SELECT bool_and(resolved_at >= stored_at) FROM quarantine") == [(True,)]
    assert _state(db)[0] == raw_before

    after = _state(db)
    assert reprocess_records(db, [FakeAdapter("1.1")]) == ReprocessReport(0, 0, 0, 0, ())
    assert _state(db) == after


def test_still_rejected_record_stays_untouched(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter(broken=("a",)), "a")
    before = _state(db)

    for _ in range(2):
        report = reprocess_records(db, [FakeAdapter("1.1", broken=("a",))])

        [(raw_id,)] = _rows(db, "SELECT raw_id FROM quarantine")
        assert report == ReprocessReport(
            1, 0, 0, 0, (ReprocessFailure("quarantine", raw_id, "parse_error", "fake"),)
        )
        assert _state(db) == before


def test_unstorable_signal_leaves_the_quarantine_row_and_others_are_resolved(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter(broken=("a", "b")), "a", "b")

    class Partly(FakeAdapter):
        def parse(self, raw):
            self.body = "x\x00y" if raw.content == "fake:a" else ""
            return super().parse(raw)

    report = reprocess_records(db, [Partly("1.1")])

    assert (report.resolved, [f.reason for f in report.failures]) == (1, ["invalid_output"])
    assert count_rows(db) == RowCounts(2, 1, 2)
    assert _rows(db, "SELECT count(*) FROM quarantine WHERE resolved_at IS NULL") == [(1,)]


def test_outdated_signal_is_updated_in_place(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter("1.0"), "a")
    identity = "SELECT id, raw_ref, stored_at, received_at FROM signals"
    before = _rows(db, identity)

    report = reprocess_records(db, [FakeAdapter("2.0", body="yeni")])

    assert report == ReprocessReport(0, 0, 1, 1, ())
    assert _rows(db, identity) == before
    assert _rows(db, "SELECT title, body, provenance->>'adapter_version' FROM signals") == [
        ("a v2.0", "yeni", "2.0")
    ]
    after = _state(db)
    assert reprocess_records(db, [FakeAdapter("2.0", body="yeni")]) == ReprocessReport(
        0, 0, 0, 0, ()
    )
    assert _state(db) == after


def test_update_rewrites_grouping_fields_and_regrouping_reflects_them(db, tmp_path):
    occurred = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)

    class Changed(FakeAdapter):
        def parse(self, raw):
            return self.build_signal(
                raw,
                source_type="app_log",
                title="yeni",
                occurred_at=occurred,
                entity="search",
                kind="outage",
                dedup_key="same",
            )

    _ingest(db, tmp_path, FakeAdapter("1.0"), "a", "b")
    group_signals(db)
    fields = "SELECT occurred_at, entity, kind, dedup_key FROM signals"
    assert _rows(db, fields) == [(None, "payment", "unknown", None)] * 2

    assert reprocess_records(db, [Changed("2.0")]) == ReprocessReport(0, 0, 2, 2, ())

    assert _rows(db, fields) == [(occurred, "search", "outage", "same")] * 2
    report = group_signals(db)
    assert (report.signals, report.incidents) == (2, 1)
    assert _rows(db, "SELECT first_at, last_at, entities, kinds, signal_count FROM incidents") == [
        (occurred, occurred, ["search"], ["outage"], 2)
    ]


def test_server_side_data_error_fails_only_that_record(db, tmp_path):
    words = ("a", "b", "c")
    _ingest(db, tmp_path, FakeAdapter(broken=words), *words)
    order = _rows(db, "SELECT raw_id, content FROM raw_records ORDER BY stored_at, raw_id")
    # İşlenme sırasında ortadaki kayıt: hem öncekinin hem sonrakinin kaldığı görülür.
    middle_id, content = order[1]
    title = f"{content.removeprefix('fake:').strip()} v1.1"
    with db.transaction():
        db.execute(
            sql.SQL(
                """
                CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.title = {} THEN
                        RAISE EXCEPTION 'refused' USING ERRCODE = 'data_exception';
                    END IF;
                    RETURN NEW;
                END $$
                """
            ).format(sql.Literal(title))
        )
        db.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON signals FOR EACH ROW EXECUTE FUNCTION refuse()"
        )

    report = reprocess_records(db, [FakeAdapter("1.1")])

    assert (report.resolved, report.failures) == (
        2,
        (ReprocessFailure("quarantine", middle_id, "invalid_output", "fake"),),
    )
    assert count_rows(db) == RowCounts(3, 2, 3)
    assert _rows(db, "SELECT raw_id FROM quarantine WHERE resolved_at IS NULL") == [(middle_id,)]


@pytest.mark.parametrize(
    ("broken", "table"),
    [(("a",), "quarantine"), ((), "signals")],
    ids=["quarantine-row", "outdated-signal"],
)
def test_a_held_row_lock_ends_in_an_error(db, db_url, tmp_path, monkeypatch, broken, table):
    assert reprocess.LOCK_TIMEOUT_MS == 30_000
    _ingest(db, tmp_path, FakeAdapter("1.0", broken=broken), "a")
    before = _state(db)
    monkeypatch.setattr(reprocess, "LOCK_TIMEOUT_MS", 200)

    with connect_test_db(db_url) as holder:
        # Sınır çalışmazsa sunucu bu oturumu kapatır: test asılı kalmaz, düşer.
        holder.execute("SET idle_in_transaction_session_timeout = '10s'")
        holder.execute(f"SELECT 1 FROM {table} FOR UPDATE")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            reprocess_records(db, [FakeAdapter("2.0")])

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _state(db) == before


def test_current_version_signal_is_not_touched(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter("1.0"), "a")
    before = _state(db)

    assert reprocess_records(db, [FakeAdapter("1.0", body="farklı")]).signals_checked == 0
    assert _state(db) == before


@pytest.mark.parametrize(
    ("adapters", "reason"),
    [
        ([FakeAdapter("2.0", broken=("a",))], "parse_error"),
        ([FakeAdapter("2.0", body="x\x00y")], "invalid_output"),
        ([], "no_adapter"),
    ],
    ids=["rejected", "unstorable", "adapter-gone"],
)
def test_failing_renormalization_keeps_the_old_signal(db, tmp_path, adapters, reason):
    _ingest(db, tmp_path, FakeAdapter("1.0"), "a")
    before = _state(db)

    report = reprocess_records(db, adapters)

    assert (report.signals_checked, report.updated) == (1, 0)
    assert [(f.target, f.reason) for f in report.failures] == [("signal", reason)]
    assert _state(db) == before


def test_llm_signals_are_not_reprocessed(db):
    raw = RawRecord(source_id="s", content="fake:a", received_at=RECEIVED)
    provenance = Provenance(adapter="fake", adapter_version="0.1", method="llm_fallback", model="m")
    signal = Signal(
        raw_ref=raw.raw_id,
        source_id="s",
        source_type="app_log",
        received_at=RECEIVED,
        title="llm",
        confidence=0.5,
        provenance=provenance,
    )
    with db.transaction():
        insert_raw(db, raw)
        insert_signal(db, signal)

    assert reprocess_records(db, [FakeAdapter("2.0")]).signals_checked == 0


def test_raw_id_mismatch_is_a_loud_error_and_nothing_changes(db, tmp_path):
    _ingest(db, tmp_path, FakeAdapter(broken=("a", "b")), "a", "b")
    with db.transaction():
        db.execute("UPDATE raw_records SET content = 'fake:gizli' WHERE content = 'fake:b'")
    before = _state(db)

    with pytest.raises(RawIdMismatchError) as info:
        reprocess_records(db, [FakeAdapter("1.1")])

    assert "gizli" not in str(info.value)
    assert _state(db) == before


def test_other_database_errors_are_not_swallowed(db, tmp_path, monkeypatch):
    _ingest(db, tmp_path, FakeAdapter(broken=("a",)), "a")
    before = _state(db)

    def failing(conn, raw_id):
        conn.execute("SELECT * FROM no_such_table")

    monkeypatch.setattr(reprocess, "resolve_quarantine", failing)

    with pytest.raises(psycopg.errors.UndefinedTable):
        reprocess_records(db, [FakeAdapter("1.1")])

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _state(db) == before


def test_refuses_a_connection_with_an_open_transaction(db):
    db.execute("SELECT 1")

    with pytest.raises(RuntimeError, match="idle"):
        reprocess_records(db, [])
