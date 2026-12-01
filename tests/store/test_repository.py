"""Ham kayıt, sinyal ve karantina yazımı: gerçek Postgres üzerinde."""

from datetime import datetime, timedelta, timezone
from typing import get_args

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from cribrum.core.adapter import Rejected, RejectReason
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.store import RowCounts, count_rows, insert_quarantine, insert_raw, insert_signal
from db_support import connect_test_db

ISTANBUL = timezone(timedelta(hours=3))
RECEIVED = datetime(2026, 11, 21, 11, 0, 0, 123456, tzinfo=ISTANBUL)


def _raw(content: str = "içerik", **overrides) -> RawRecord:
    values = {"source_id": "synthetic-test", "content": content, "received_at": RECEIVED}
    return RawRecord(**{**values, **overrides})


def _signal(raw: RawRecord, **overrides) -> Signal:
    values = {
        "raw_ref": raw.raw_id,
        "source_id": raw.source_id,
        "source_type": "app_log",
        "received_at": raw.received_at,
        "title": "Ödeme hatası",
        "confidence": 0.5,
        "provenance": Provenance(adapter="test", adapter_version="1.0", method="deterministic"),
    }
    return Signal(**{**values, **overrides})


def _load(conn: psycopg.Connection, records: list[RawRecord]) -> int:
    """Alımın küçük bir benzeri: yalnız yeni ham kayda sinyal yazar."""
    new = 0
    with conn.transaction():
        for raw in records:
            if insert_raw(conn, raw):
                insert_signal(conn, _signal(raw))
                new += 1
    return new


def _fetch_one(conn: psycopg.Connection, query: str) -> dict:
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query).fetchone()


@pytest.mark.parametrize("autocommit", [False, True])
def test_loading_the_same_records_twice_does_not_duplicate(db, db_url, autocommit):
    db.autocommit = autocommit
    records = [_raw("a"), _raw("b"), _raw("a", locator="f.csv:2")]

    assert _load(db, records) == 3
    assert _load(db, records) == 0
    assert count_rows(db) == RowCounts(raw_records=3, signals=3, quarantine=0)
    assert db.info.transaction_status == TransactionStatus.IDLE

    with connect_test_db(db_url) as other:
        assert count_rows(other) == RowCounts(3, 3, 0)


def test_first_arrival_time_is_kept(db):
    first = _raw()
    later = _raw(received_at=RECEIVED + timedelta(days=1))
    with db.transaction():
        assert insert_raw(db, first) is True
        assert insert_raw(db, later) is False
        insert_signal(db, _signal(first))

    stored = _fetch_one(db, "SELECT received_at FROM raw_records")
    assert stored["received_at"] == first.received_at


def test_signal_round_trip_in_another_time_zone(db):
    raw = _raw('{"mesaj": "çğıöşü İ 漢 😀"}\r\n\tson', locator="forms.csv:42")
    signal = _signal(
        raw,
        occurred_at=datetime(2026, 11, 20, 23, 59, 59, 999999, tzinfo=ISTANBUL),
        entity="payment_api",
        kind="error",
        body="satır 1\nsatır 2 \\x00 '; DROP TABLE signals; --",
        truncated=True,
        attributes={"s": "ş", "i": 7, "big": 2**63, "f": 1.5, "whole": 1.0, "b": False, "n": None},
        dedup_key="k-1",
        confidence=0.123456789012345,
    )
    with db.transaction():
        insert_raw(db, raw)
        insert_signal(db, signal)
    with db.transaction():
        db.execute("SET LOCAL timezone = 'America/New_York'")
        with db.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute("SELECT * FROM signals").fetchone()
            stored_raw = cursor.execute("SELECT * FROM raw_records").fetchone()

    stored_at = row.pop("stored_at")
    assert stored_at.tzinfo is not None
    assert row.pop("incident_id") is None
    assert row.pop("needs_grouping") is True
    loaded = Signal.model_validate(row)
    assert loaded == signal
    assert {k: type(v) for k, v in loaded.attributes.items()} == {
        k: type(v) for k, v in signal.attributes.items()
    }
    del stored_raw["stored_at"], stored_raw["raw_id"]
    assert RawRecord(**stored_raw) == raw


def test_empty_content_and_missing_optionals_are_stored(db):
    raw = _raw("")
    with db.transaction():
        insert_raw(db, raw)
        insert_signal(db, _signal(raw))

    row = _fetch_one(db, "SELECT occurred_at, dedup_key, body, attributes FROM signals")
    assert row == {"occurred_at": None, "dedup_key": None, "body": "", "attributes": {}}


def test_uncommitted_load_is_invisible_and_lost_on_close(db, db_url):
    """İşlem sınırı çağıranındır: commit'siz kapanan bağlantı hiçbir şey bırakmaz."""
    raw = _raw()
    assert insert_raw(db, raw) is True
    assert db.info.transaction_status == TransactionStatus.INTRANS
    db.close()

    with connect_test_db(db_url) as other:
        assert count_rows(other) == RowCounts(0, 0, 0)


def test_failure_in_the_middle_rolls_back_the_whole_block(db):
    good, bad = _raw("a"), _raw("nul \x00 içeren")

    with pytest.raises(psycopg.DataError):
        _load(db, [good, bad])

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert count_rows(db) == RowCounts(0, 0, 0)


def test_insert_raw_refuses_autocommit_without_a_transaction(db):
    db.autocommit = True

    with pytest.raises(RuntimeError, match="transaction"):
        insert_raw(db, _raw())

    assert count_rows(db) == RowCounts(0, 0, 0)


@pytest.mark.parametrize(
    "overrides",
    [
        {"content": "a\x00b"},
        {"source_id": "a\x00b"},
        {"locator": "a\x00b"},
    ],
)
def test_nul_in_raw_record_is_a_loud_error(db, overrides):
    with pytest.raises(psycopg.DataError, match="NUL"), db.transaction():
        insert_raw(db, _raw(**overrides))

    assert count_rows(db) == RowCounts(0, 0, 0)


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": "a\x00b"},
        {"body": "a\x00b"},
        {"attributes": {"k": "a\x00b"}},
        {"attributes": {"k": "a\ud800b"}},
        {"attributes": {"k": float("nan")}},
        {"attributes": {"k": float("inf")}},
    ],
)
def test_unstorable_signal_errors_and_the_raw_record_can_still_be_quarantined(db, overrides):
    """Ham kayıt temizdir (ör. JSON'da `\\u0000` kaçışı) ama çözülen sinyal saklanamaz."""
    raw = _raw('{"msg": "a\\u0000b"}')
    # Şema bu değerleri kabul eder; reddeden veritabanı yazımıdır.
    signal = _signal(raw, **overrides)

    with db.transaction():
        assert insert_raw(db, raw) is True
        try:
            with db.transaction():  # savepoint: hata ham kaydı geri almaz
                insert_signal(db, signal)
        except (psycopg.DataError, UnicodeEncodeError) as exc:
            error = exc
        else:
            pytest.fail("unstorable signal was accepted silently")
        insert_quarantine(db, Rejected(raw.raw_id, "invalid_output", str(error), "test"))

    assert count_rows(db) == RowCounts(raw_records=1, signals=0, quarantine=1)


def test_quarantine_detail_with_unstorable_characters_is_escaped_visibly(db):
    raw = _raw()
    detail = "bad value 'a\x00b' and \ud800"
    with db.transaction():
        insert_raw(db, raw)
        insert_quarantine(db, Rejected(raw.raw_id, "parse_error", detail, "test"))

    row = _fetch_one(db, "SELECT detail FROM quarantine")
    assert row["detail"] == "bad value 'a\\x00b' and \\ud800"


@pytest.mark.parametrize("reason", get_args(RejectReason))
def test_every_reject_reason_is_accepted(db, reason):
    raw = _raw()
    with db.transaction():
        insert_raw(db, raw)
        insert_quarantine(db, Rejected(raw.raw_id, reason, "ayrıntı"))

    assert count_rows(db) == RowCounts(1, 0, 1)


def test_second_signal_or_quarantine_for_a_record_is_an_error(db):
    raw = _raw()
    rejected = Rejected(raw.raw_id, "no_adapter", "x")
    _load(db, [raw])

    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        insert_signal(db, _signal(raw))
    with db.transaction():
        db.execute("DELETE FROM signals")
        insert_quarantine(db, rejected)
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        insert_quarantine(db, rejected)


def test_signal_and_quarantine_need_an_existing_raw_record(db):
    raw = _raw()

    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        insert_signal(db, _signal(raw))
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        insert_quarantine(db, Rejected(raw.raw_id, "no_adapter", "x"))
