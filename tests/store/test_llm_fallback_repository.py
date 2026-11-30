"""LLM yedeğinin depo erişimi: karantina okuma ve sinyal yazma (gerçek Postgres)."""

import threading
import time
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.core.adapter import Rejected
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.ingest import reprocess_records
from cribrum.store import (
    insert_quarantine,
    insert_raw,
    insert_signal,
    lock_unresolved_quarantine,
    read_unresolved_quarantine,
    resolve_quarantine,
    save_llm_fallback_signal,
)
from db_support import connect_test_db

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
LLM = Provenance(adapter="llm", adapter_version="1.0", method="llm_fallback", model="test-model")


def _raw(content: str) -> RawRecord:
    return RawRecord(source_id="synthetic-test", content=content, received_at=RECEIVED)


def _quarantine(conn: psycopg.Connection, *contents: str) -> list[RawRecord]:
    """Kayıtları aynı işlemde (aynı `stored_at`) karantinaya yazar."""
    records = [_raw(content) for content in contents]
    with conn.transaction():
        for raw in records:
            insert_raw(conn, raw)
            insert_quarantine(conn, Rejected(raw.raw_id, "no_adapter", "tanınmadı"))
    return records


def _signal(raw: RawRecord, **overrides) -> Signal:
    values = {
        "raw_ref": raw.raw_id,
        "source_id": raw.source_id,
        "source_type": "support_form",
        "received_at": raw.received_at,
        "title": "Ödeme sayfası açılmıyor",
        "confidence": 0.6,
        "provenance": LLM,
    }
    return Signal(**{**values, **overrides})


def _rows(conn: psycopg.Connection, query: str, *params) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query, params).fetchall()


def _unresolved(conn: psycopg.Connection) -> list[str]:
    query = "SELECT raw_id FROM quarantine WHERE resolved_at IS NULL ORDER BY raw_id"
    return [r[0] for r in _rows(conn, query)]


def test_unresolved_records_are_read_in_order_with_a_limit_and_a_cursor(db):
    first = _quarantine(db, "a", "b", "c")
    later = _quarantine(db, "dördüncü kayıt")
    with db.transaction():
        resolve_quarantine(db, first[1].raw_id)

    expected = sorted(r.raw_id for r in (first[0], first[2])) + [later[0].raw_id]

    page = read_unresolved_quarantine(db, limit=2)
    rest = read_unresolved_quarantine(db, limit=2, after=page[-1])

    assert [r.raw_id for r in page + rest] == expected
    assert read_unresolved_quarantine(db, limit=10, after=rest[-1]) == []
    assert db.info.transaction_status == TransactionStatus.IDLE

    (last,) = rest
    assert last.content == "dördüncü kayıt"
    assert last.source_id == "synthetic-test"
    assert last.received_at == RECEIVED
    assert (last.reason, last.detail, last.adapter) == ("no_adapter", "tanınmadı", None)
    assert last.quarantined_at > page[0].quarantined_at
    # İçerik ve hata açıklaması günlüğe düşmesin.
    assert "dördüncü" not in repr(last)
    assert "tanınmadı" not in repr(last)


def test_reading_holds_no_lock(db, db_url):
    (raw,) = _quarantine(db, "a")
    read_unresolved_quarantine(db, limit=1)

    with connect_test_db(db_url) as other:
        other.execute("SET lock_timeout = '1s'")
        assert len(lock_unresolved_quarantine(other)) == 1


def test_limit_must_be_positive(db):
    with pytest.raises(ValueError, match="limit"):
        read_unresolved_quarantine(db, limit=0)


def test_content_is_cut_in_the_query_and_the_full_length_is_kept(db):
    long_text = "ğ" * 30 + "\U0001f600" + "ş" * 100
    (raw,) = _quarantine(db, long_text)

    (cut,) = read_unresolved_quarantine(db, limit=1, content_chars=31)
    (full,) = read_unresolved_quarantine(db, limit=1)

    # Karakter sayılır (bayt değil): çok baytlı harf ve emoji bölünmez.
    assert cut.content == "ğ" * 30 + "\U0001f600"
    assert cut.content_length == full.content_length == len(long_text)
    assert full.content == long_text
    # Ham kayıt değişmez.
    assert _rows(db, "SELECT content FROM raw_records WHERE raw_id = %s", raw.raw_id) == [
        (long_text,)
    ]


def test_cursor_query_also_cuts_the_content(db):
    first, second = _quarantine(db, "birinci kayıt", "ikinci kayıt uzun")
    page = read_unresolved_quarantine(db, limit=1, content_chars=3)

    (rest,) = read_unresolved_quarantine(db, limit=1, after=page[0], content_chars=3)

    assert len(page[0].content) == len(rest.content) == 3
    assert {page[0].content_length, rest.content_length} == {
        len(first.content),
        len(second.content),
    }


@pytest.mark.parametrize("chars", [0, -1, 2**31])
def test_content_chars_must_be_in_range(db, chars):
    with pytest.raises(ValueError, match="content_chars"):
        read_unresolved_quarantine(db, limit=1, content_chars=chars)


def test_signal_is_written_and_the_row_resolved_together_and_committed(db, db_url):
    (raw,) = _quarantine(db, "a")

    assert save_llm_fallback_signal(db, _signal(raw)) is True
    assert db.info.transaction_status == TransactionStatus.IDLE

    with connect_test_db(db_url) as other, other.transaction():
        (provenance,) = other.execute(
            "SELECT provenance FROM signals WHERE raw_ref = %s", (raw.raw_id,)
        ).fetchone()
        (resolved,) = other.execute(
            "SELECT resolved_at IS NOT NULL FROM quarantine WHERE raw_id = %s", (raw.raw_id,)
        ).fetchone()
    assert provenance["method"] == "llm_fallback"
    assert provenance["model"] == "test-model"
    assert resolved
    assert read_unresolved_quarantine(db, limit=10) == []


def test_second_write_for_the_same_record_changes_nothing(db):
    (raw,) = _quarantine(db, "a")
    save_llm_fallback_signal(db, _signal(raw))
    before = _rows(db, "SELECT xmin::text, resolved_at FROM quarantine")

    assert save_llm_fallback_signal(db, _signal(raw, title="başka yanıt")) is False

    assert _rows(db, "SELECT title FROM signals") == [("Ödeme sayfası açılmıyor",)]
    assert _rows(db, "SELECT xmin::text, resolved_at FROM quarantine") == before


def test_row_resolved_by_another_writer_meanwhile_gets_no_second_signal(db, db_url):
    """Başka yazıcı (burada `reprocess`'in yazma yolu) satırı kilitlemişken yazma bekler,
    sonra satırı çözülmüş görür."""
    (raw,) = _quarantine(db, "a")
    outcome: list[bool | Exception] = []

    with connect_test_db(db_url) as holder:
        with holder.transaction():
            assert [r.raw_id for r in lock_unresolved_quarantine(holder)] == [raw.raw_id]

            def write() -> None:
                try:
                    outcome.append(save_llm_fallback_signal(db, _signal(raw)))
                except Exception as exc:  # ana iş parçacığında sonuçla birlikte görülür
                    outcome.append(exc)

            worker = threading.Thread(target=write)
            worker.start()
            time.sleep(0.5)
            assert worker.is_alive()  # kilidi bekliyor

            deterministic = Provenance(
                adapter="test", adapter_version="1.0", method="deterministic"
            )
            insert_signal(holder, _signal(raw, title="deterministik", provenance=deterministic))
            resolve_quarantine(holder, raw.raw_id)
        worker.join(timeout=10)

    assert outcome == [False]
    assert _rows(db, "SELECT title FROM signals") == [("deterministik",)]


def test_failed_signal_write_leaves_the_row_unresolved(db):
    (raw,) = _quarantine(db, "a")

    with pytest.raises(psycopg.DataError):
        save_llm_fallback_signal(db, _signal(raw, title="NUL \x00 karakteri"))

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _unresolved(db) == [raw.raw_id]
    assert _rows(db, "SELECT count(*) FROM signals") == [(0,)]


def test_deterministic_signal_is_refused(db):
    (raw,) = _quarantine(db, "a")
    deterministic = Provenance(adapter="test", adapter_version="1.0", method="deterministic")

    with pytest.raises(ValueError, match="llm_fallback"):
        save_llm_fallback_signal(db, _signal(raw, provenance=deterministic))

    assert _unresolved(db) == [raw.raw_id]


def test_record_without_a_quarantine_row_is_an_error(db):
    raw = _raw("a")
    with db.transaction():
        insert_raw(db, raw)

    with pytest.raises(LookupError, match="quarantine row"):
        save_llm_fallback_signal(db, _signal(raw))

    assert _rows(db, "SELECT count(*) FROM signals") == [(0,)]


def test_write_refuses_an_open_transaction(db):
    (raw,) = _quarantine(db, "a")
    db.execute("SELECT 1")  # örtük işlem açar

    with pytest.raises(RuntimeError, match="idle connection"):
        save_llm_fallback_signal(db, _signal(raw))


def test_reprocess_leaves_llm_signals_and_their_rows_alone(db):
    resolved, unresolved = _quarantine(db, "a", "b")
    save_llm_fallback_signal(db, _signal(resolved))
    before = _rows(db, "SELECT xmin::text, to_jsonb(s) FROM signals s")

    # Adaptör yok: deterministik sinyallerin hepsi "eski" sayılırdı; LLM sinyali sayılmaz.
    report = reprocess_records(db, [])

    assert report.quarantine_checked == 1  # yalnız çözülmemiş satır
    assert report.signals_checked == 0
    assert [f.raw_id for f in report.failures] == [unresolved.raw_id]
    assert _rows(db, "SELECT xmin::text, to_jsonb(s) FROM signals s") == before
    assert _unresolved(db) == [unresolved.raw_id]
