"""Sürekli çalışan işçilerin süreli sahiplenmesi (gerçek Postgres, `_test` veritabanı)."""

import threading
import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from cribrum.core.adapter import Rejected
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.grouping import group_signals
from cribrum.store import (
    claim_incidents,
    claim_quarantine,
    claims,
    complete_incident_claim,
    complete_quarantine_claim,
    fail_incident_claim,
    fail_quarantine_claim,
    insert_quarantine,
    insert_raw,
    insert_signal,
    list_pending_incidents,
    lock_unresolved_quarantine,
    read_unresolved_quarantine,
    release_incident_claim,
    release_quarantine_claim,
    save_llm_fallback_signal,
)
from db_support import connect_test_db

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
START = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
LEASE = timedelta(minutes=10)
LLM = Provenance(adapter="llm", adapter_version="1.0", method="llm_fallback", model="test-model")


def _quarantine(conn: psycopg.Connection, *contents: str) -> list[RawRecord]:
    """Kayıtları ayrı işlemlerde (artan `stored_at`) karantinaya yazar."""
    records = []
    for content in contents:
        raw = RawRecord(source_id="synthetic-test", content=content, received_at=RECEIVED)
        with conn.transaction():
            insert_raw(conn, raw)
            insert_quarantine(conn, Rejected(raw.raw_id, "no_adapter", "tanınmadı"))
        records.append(raw)
    return records


def _llm_signal(raw: RawRecord) -> Signal:
    return Signal(
        raw_ref=raw.raw_id,
        source_id=raw.source_id,
        source_type="unknown",
        received_at=raw.received_at,
        title="Ödeme sayfası açılmıyor",
        confidence=0.3,
        provenance=LLM,
    )


def _incident_signal(
    name: str, minutes: float = 0, entity: str = "payment"
) -> tuple[RawRecord, Signal]:
    raw = RawRecord(source_id="synthetic-test", content=name, received_at=START)
    return raw, Signal(
        raw_ref=raw.raw_id,
        source_id="synthetic-test",
        source_type="app_log",
        received_at=START,
        occurred_at=START + timedelta(minutes=minutes),
        entity=entity,
        kind="error",
        title=name,
        body=f"gövde {name}",
        confidence=1.0,
        provenance=Provenance(adapter="test", adapter_version="1.0", method="deterministic"),
    )


def _incidents(conn: psycopg.Connection, *specs: tuple[str, float, str]) -> list[str]:
    """Her `(ad, dakika, varlık)` ayrı olay olur; olay kimlikleri `(first_at, id)` sırasıyla."""
    with conn.transaction():
        for name, minutes, entity in specs:
            raw, signal = _incident_signal(name, minutes, entity)
            insert_raw(conn, raw)
            insert_signal(conn, signal)
    group_signals(conn)
    return [i.id for i in list_pending_incidents(conn)]


def _rows(conn: psycopg.Connection, query: str, *params) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query, params).fetchall()


def _expire(conn: psycopg.Connection, table: str) -> None:
    """Süreyi geçmişe çeker: sahibi ölmüş işçi."""
    with conn.transaction():
        conn.execute(
            f"UPDATE {table} SET claimed_at = now() - interval '2 minutes', "
            "lease_until = now() - interval '1 minute' WHERE lease_until IS NOT NULL"
        )


def _retry_now(conn: psycopg.Connection, table: str) -> None:
    with conn.transaction():
        conn.execute(f"UPDATE {table} SET retry_at = now() - interval '1 second'")


# --- karantina ----------------------------------------------------------------------------


def test_quarantine_is_claimed_in_queue_order_and_committed(db, db_url):
    records = _quarantine(db, "a", "b", "c")

    first = claim_quarantine(db, worker="w1", lease=LEASE, limit=2)
    rest = claim_quarantine(db, worker="w1", lease=LEASE, limit=5)

    assert [c.record.raw_id for c in first + rest] == [r.raw_id for r in records]
    assert claim_quarantine(db, worker="w1", lease=LEASE) == []
    assert db.info.transaction_status == TransactionStatus.IDLE
    claim = first[0]
    assert (claim.worker, claim.attempts) == ("w1", 1)
    assert claim.record.content == "a"
    assert claim.record.reason == "no_adapter"
    with connect_test_db(db_url) as other, other.transaction():
        (seconds,) = other.execute(
            "SELECT extract(epoch FROM lease_until - claimed_at) FROM quarantine_claims "
            "WHERE raw_id = %s AND claim_token = %s AND claimed_by = 'w1'",
            (claim.record.raw_id, claim.token),
        ).fetchone()
    assert float(seconds) == LEASE.total_seconds()


def test_content_is_cut_like_the_reader(db):
    _quarantine(db, "ğ" * 50)

    (claim,) = claim_quarantine(db, worker="w", lease=LEASE, content_chars=3)

    assert claim.record.content == "ğğğ"
    assert claim.record.content_length == 50


def test_claim_holds_no_lock_after_it_returns(db, db_url):
    """Model çağrısı sırasında açık işlem ve kilit yok: yeniden işleme satırı kilitleyebilir."""
    _quarantine(db, "a")
    claim_quarantine(db, worker="w", lease=LEASE)

    with connect_test_db(db_url) as other, other.transaction():
        other.execute("SET LOCAL lock_timeout = '1s'")
        assert len(lock_unresolved_quarantine(other)) == 1
        other.execute("SELECT 1 FROM quarantine_claims FOR UPDATE")


def test_two_connections_claiming_at_once_never_get_the_same_record(db, db_url):
    records = _quarantine(db, *[f"kayıt {n}" for n in range(30)])
    workers = 4
    start = threading.Barrier(workers)
    taken: list[list[str]] = [[] for _ in range(workers)]
    errors: list[Exception] = []

    def work(index: int) -> None:
        try:
            with connect_test_db(db_url) as conn:
                start.wait()
                while found := claim_quarantine(conn, worker=f"w{index}", lease=LEASE):
                    taken[index].extend(c.record.raw_id for c in found)
        except Exception as exc:  # ana iş parçacığında görülür
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    every = [raw_id for part in taken for raw_id in part]
    assert sorted(every) == sorted(r.raw_id for r in records)  # her kayıt tam bir kez
    assert _rows(db, "SELECT count(*) FROM quarantine_claims WHERE attempts <> 1") == [(0,)]


def test_a_claim_in_progress_is_skipped_without_waiting(db, db_url):
    first, second = _quarantine(db, "a", "b")
    claim_quarantine(db, worker="w", lease=LEASE, limit=2)
    _expire(db, "quarantine_claims")

    with connect_test_db(db_url) as holder, holder.transaction():
        # Başka bir işçinin o an süren alma işlemi: ilk satır kilitli.
        holder.execute(
            "SELECT 1 FROM quarantine_claims WHERE raw_id = %s FOR UPDATE", (first.raw_id,)
        )
        began = time.monotonic()
        (claim,) = claim_quarantine(db, worker="w2", lease=LEASE)
        assert time.monotonic() - began < 2

    assert claim.record.raw_id == second.raw_id


def test_rows_locked_by_reprocess_are_skipped_without_waiting(db, db_url):
    _quarantine(db, "a")

    with connect_test_db(db_url) as holder, holder.transaction():
        lock_unresolved_quarantine(holder)
        began = time.monotonic()
        assert claim_quarantine(db, worker="w", lease=LEASE) == []
        assert time.monotonic() - began < 2

    assert len(claim_quarantine(db, worker="w", lease=LEASE)) == 1


def test_expired_lease_is_claimed_again_and_the_old_owner_can_change_nothing(db):
    (raw,) = _quarantine(db, "a")
    (old,) = claim_quarantine(db, worker="ölen", lease=LEASE)
    assert claim_quarantine(db, worker="w2", lease=LEASE) == []

    _expire(db, "quarantine_claims")
    (new,) = claim_quarantine(db, worker="w2", lease=LEASE)
    before = _rows(db, "SELECT to_jsonb(c) FROM quarantine_claims c")

    assert new.attempts == 2  # ölen işçinin alması da sayılır
    assert new.token != old.token
    assert release_quarantine_claim(db, old) is False
    assert fail_quarantine_claim(db, old, error="geç kaldı") is None
    assert save_llm_fallback_signal(db, _llm_signal(raw)) is True
    assert complete_quarantine_claim(db, old) is False
    assert _rows(db, "SELECT to_jsonb(c) FROM quarantine_claims c") == before


def test_completed_record_is_not_claimed_again(db):
    (raw,) = _quarantine(db, "a")
    (claim,) = claim_quarantine(db, worker="w", lease=LEASE)

    assert save_llm_fallback_signal(db, _llm_signal(raw)) is True
    assert complete_quarantine_claim(db, claim) is True
    assert complete_quarantine_claim(db, claim) is False  # ikinci çağrı bir şey değiştirmez

    assert claim_quarantine(db, worker="w", lease=LEASE) == []
    assert _rows(
        db, "SELECT claim_token, attempts, last_error, retry_at FROM quarantine_claims"
    ) == [(None, 0, None, None)]


def test_unresolved_record_cannot_be_completed(db):
    _quarantine(db, "a")
    (claim,) = claim_quarantine(db, worker="w", lease=LEASE)

    with pytest.raises(ValueError, match="fail_quarantine_claim"):
        complete_quarantine_claim(db, claim)

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert _rows(db, "SELECT claim_token FROM quarantine_claims") == [(claim.token,)]


def test_failure_backs_off_and_gives_up_after_the_last_attempt(db):
    _quarantine(db, "a")
    backoffs = []
    for attempt in range(1, 4):
        (claim,) = claim_quarantine(db, worker="w", lease=LEASE, max_attempts=3)
        assert claim.attempts == attempt
        outcome = fail_quarantine_claim(db, claim, error="invalid_output", max_attempts=3)
        assert outcome == ("gave_up" if attempt == 3 else "retry")
        ((seconds,),) = _rows(
            db, "SELECT round(extract(epoch FROM retry_at - now())) FROM quarantine_claims"
        )
        backoffs.append(float(seconds))
        if attempt < 3:
            # Geri çekilme süresi dolmadan alınmaz.
            assert claim_quarantine(db, worker="w", lease=LEASE) == []
            _retry_now(db, "quarantine_claims")

    assert backoffs[:2] == [60, 120]
    _retry_now(db, "quarantine_claims")
    assert claim_quarantine(db, worker="w", lease=LEASE) == []
    assert _rows(
        db, "SELECT attempts, last_error, gave_up_at IS NOT NULL FROM quarantine_claims"
    ) == [(3, "invalid_output", True)]
    # Elle komutun okuması değişmez: vazgeçilen kayıt orada hâlâ görünür.
    assert len(read_unresolved_quarantine(db, limit=10)) == 1


def test_backoff_is_capped(db):
    _quarantine(db, "a")
    with db.transaction():
        db.execute(
            "INSERT INTO quarantine_claims (raw_id, attempts) SELECT raw_id, 40 FROM quarantine"
        )

    (claim,) = claim_quarantine(db, worker="w", lease=LEASE, max_attempts=100)
    fail_quarantine_claim(db, claim, error="x", max_attempts=100)

    ((seconds,),) = _rows(
        db, "SELECT round(extract(epoch FROM retry_at - now())) FROM quarantine_claims"
    )
    assert float(seconds) == claims.RETRY_MAX.total_seconds()


def test_permanent_failure_is_given_up_at_once_and_explicit_retry_is_kept(db):
    first, second = _quarantine(db, "a", "b")
    one, two = claim_quarantine(db, worker="w", lease=LEASE, limit=2)

    assert fail_quarantine_claim(db, one, error="unreadable", permanent=True) == "gave_up"
    assert fail_quarantine_claim(db, two, error="skipped", retry_after=timedelta(0)) == "retry"

    (again,) = claim_quarantine(db, worker="w", lease=LEASE, limit=2)
    assert again.record.raw_id == second.raw_id


def test_release_does_not_count_as_an_attempt(db):
    _quarantine(db, "a")
    (claim,) = claim_quarantine(db, worker="w", lease=LEASE)

    assert release_quarantine_claim(db, claim) is True
    assert release_quarantine_claim(db, claim) is False

    (again,) = claim_quarantine(db, worker="w", lease=LEASE)
    assert again.attempts == 1


def test_error_label_is_stored_safely_and_short(db):
    _quarantine(db, "a", "b")
    one, two = claim_quarantine(db, worker="w", lease=LEASE, limit=2)

    fail_quarantine_claim(db, one, error="NUL \x00 hatası")
    fail_quarantine_claim(db, two, error="x" * 500)

    labels = [r[0] for r in _rows(db, "SELECT last_error FROM quarantine_claims ORDER BY 1")]
    assert labels == ["NUL \\x00 hatası", "x" * claims.LABEL_MAX_CHARS]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"worker": ""}, "worker"),
        ({"worker": "   "}, "worker"),
        ({"worker": "w" * 201}, "worker"),
        ({"lease": timedelta(0)}, "lease"),
        ({"lease": timedelta(days=2)}, "lease"),
        ({"limit": 0}, "limit"),
        ({"max_attempts": 0}, "max_attempts"),
        ({"content_chars": 0}, "content_chars"),
    ],
)
def test_bad_claim_arguments_are_refused(db, kwargs, match):
    with pytest.raises(ValueError, match=match):
        claim_quarantine(db, **{"worker": "w", "lease": LEASE, **kwargs})


def test_blank_error_and_negative_retry_are_refused(db):
    _quarantine(db, "a")
    (claim,) = claim_quarantine(db, worker="w", lease=LEASE)

    with pytest.raises(ValueError, match="error"):
        fail_quarantine_claim(db, claim, error="  ")
    with pytest.raises(ValueError, match="retry_after"):
        fail_quarantine_claim(db, claim, error="x", retry_after=timedelta(seconds=-1))
    assert _rows(db, "SELECT claim_token FROM quarantine_claims") == [(claim.token,)]


def test_claim_functions_refuse_an_open_transaction(db):
    db.execute("SELECT 1")  # örtük işlem açar

    with pytest.raises(RuntimeError, match="idle connection"):
        claim_quarantine(db, worker="w", lease=LEASE)
    with pytest.raises(RuntimeError, match="idle connection"):
        claim_incidents(db, worker="w", lease=LEASE)


# --- olay (triyaj) ------------------------------------------------------------------------


def test_incidents_are_claimed_in_the_pending_order(db):
    ids = _incidents(db, ("late", 200, "payment"), ("early", 0, "search"), ("mid", 100, "auth"))
    with db.transaction():
        db.execute("UPDATE incidents SET needs_triage = false WHERE id = %s", (ids[1],))

    found = claim_incidents(db, worker="w", lease=LEASE, limit=5)

    assert [c.incident.id for c in found] == [ids[0], ids[2]]
    assert found[0].incident == list_pending_incidents(db)[0]
    assert claim_incidents(db, worker="w", lease=LEASE) == []
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_two_connections_claiming_incidents_at_once_never_get_the_same_one(db, db_url):
    ids = _incidents(db, *[(f"olay {n}", n * 100, "payment") for n in range(20)])
    workers = 4
    start = threading.Barrier(workers)
    taken: list[list[str]] = [[] for _ in range(workers)]
    errors: list[Exception] = []

    def work(index: int) -> None:
        try:
            with connect_test_db(db_url) as conn:
                start.wait()
                while found := claim_incidents(conn, worker=f"w{index}", lease=LEASE):
                    taken[index].extend(c.incident.id for c in found)
        except Exception as exc:  # ana iş parçacığında görülür
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert len(ids) == 20
    assert sorted(i for part in taken for i in part) == sorted(ids)


def test_grouping_neither_waits_for_nor_breaks_a_claim(db, db_url):
    (incident_id,) = _incidents(db, ("a", 0, "payment"))
    (claim,) = claim_incidents(db, worker="w", lease=LEASE)

    # Yeni sinyal aynı olaya katılır: gruplama olay satırını yeniden yazar.
    with db.transaction():
        raw, signal = _incident_signal("b", 1)
        insert_raw(db, raw)
        insert_signal(db, signal)
    with connect_test_db(db_url) as other:
        began = time.monotonic()
        report = group_signals(other)
        assert time.monotonic() - began < 2
    assert report.updated == 1

    # Süre dolmadan başka işçi alamaz; sahiplenme bozulmadı.
    assert claim_incidents(db, worker="w2", lease=LEASE) == []
    assert complete_incident_claim(db, claim) is True


def test_grouping_lock_does_not_block_claiming(db, db_url):
    _incidents(db, ("a", 0, "payment"))

    with connect_test_db(db_url) as holder, holder.transaction():
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (0x0C81B1,))
        began = time.monotonic()
        assert len(claim_incidents(db, worker="w", lease=LEASE)) == 1
        assert time.monotonic() - began < 2


def test_claim_of_a_deleted_incident_stays_and_can_still_be_completed(db):
    (incident_id,) = _incidents(db, ("a", 0, "payment"))
    (claim,) = claim_incidents(db, worker="w", lease=LEASE)

    with db.transaction():
        db.execute("DELETE FROM incidents")

    assert complete_incident_claim(db, claim) is True
    assert _rows(db, "SELECT incident_id, attempts FROM triage_claims") == [(incident_id, 0)]


def test_given_up_incident_is_claimed_again_after_it_changes(db):
    (incident_id,) = _incidents(db, ("a", 0, "payment"))
    (claim,) = claim_incidents(db, worker="w", lease=LEASE)
    assert fail_incident_claim(db, claim, error="LLMHTTPError 413", permanent=True) == "gave_up"
    assert claim_incidents(db, worker="w", lease=LEASE) == []

    # Gruplama olayı değiştirmezse satıra dokunmaz: hâlâ vazgeçilmiş.
    group_signals(db)
    assert claim_incidents(db, worker="w", lease=LEASE) == []

    with db.transaction():
        raw, signal = _incident_signal("b", 1)
        insert_raw(db, raw)
        insert_signal(db, signal)
    group_signals(db)

    (again,) = claim_incidents(db, worker="w", lease=LEASE)
    assert again.incident.id == incident_id
    assert again.incident.signal_count == 2
    assert again.attempts == 1
    assert _rows(db, "SELECT gave_up_at, retry_at FROM triage_claims") == [(None, None)]


def test_incident_failure_backs_off_and_counts_like_quarantine(db):
    _incidents(db, ("a", 0, "payment"))

    (claim,) = claim_incidents(db, worker="w", lease=LEASE, max_attempts=2)
    assert fail_incident_claim(db, claim, error="LLMTimeoutError", max_attempts=2) == "retry"
    assert claim_incidents(db, worker="w", lease=LEASE, max_attempts=2) == []
    _retry_now(db, "triage_claims")

    (claim,) = claim_incidents(db, worker="w", lease=LEASE, max_attempts=2)
    assert claim.attempts == 2
    assert fail_incident_claim(db, claim, error="LLMTimeoutError", max_attempts=2) == "gave_up"
    _retry_now(db, "triage_claims")
    assert claim_incidents(db, worker="w", lease=LEASE, max_attempts=2) == []


def test_completed_incident_that_needs_triage_again_is_claimed_with_fresh_counts(db):
    _incidents(db, ("a", 0, "payment"))
    (claim,) = claim_incidents(db, worker="w", lease=LEASE)
    fail_incident_claim(db, claim, error="x", retry_after=timedelta(0))
    (claim,) = claim_incidents(db, worker="w", lease=LEASE)
    assert claim.attempts == 2

    # Sonuç yazıldı ama bayrak açık kaldı (sinyaller arada değişti): yeniden alınır.
    assert complete_incident_claim(db, claim) is True
    (again,) = claim_incidents(db, worker="w", lease=LEASE)
    assert again.attempts == 1


def test_dead_worker_incident_is_claimed_again(db):
    _incidents(db, ("a", 0, "payment"))
    (old,) = claim_incidents(db, worker="ölen", lease=LEASE)

    _expire(db, "triage_claims")
    (new,) = claim_incidents(db, worker="w2", lease=LEASE)

    assert (new.worker, new.attempts) == ("w2", 2)
    assert complete_incident_claim(db, old) is False
    assert release_incident_claim(db, old) is False
    assert release_incident_claim(db, new) is True
    (again,) = claim_incidents(db, worker="w3", lease=LEASE)
    assert again.attempts == 2


@pytest.mark.parametrize("max_attempts", [1, claims.MAX_CLAIM_ATTEMPTS])
def test_record_whose_workers_always_die_is_not_claimed_again(db, max_attempts):
    """İşçiyi her seferinde öldüren kayıt: hiç `fail` çağrılmadan süre dolar; deneme hakkı
    bitince kayıt bir daha alınmaz (sonsuz yeniden alma yok)."""
    _quarantine(db, "a")
    for attempt in range(1, max_attempts + 1):
        (claim,) = claim_quarantine(
            db, worker=f"ölen{attempt}", lease=LEASE, max_attempts=max_attempts
        )
        assert claim.attempts == attempt
        _expire(db, "quarantine_claims")

    assert claim_quarantine(db, worker="w", lease=LEASE, max_attempts=max_attempts) == []
    assert _rows(db, "SELECT attempts, gave_up_at, last_error FROM quarantine_claims") == [
        (max_attempts, None, None)
    ]
    # Elle yeniden işleme yolu açık kalır: satır çözülmemiş durur.
    assert len(read_unresolved_quarantine(db, limit=10)) == 1


@pytest.mark.parametrize("max_attempts", [1, claims.MAX_CLAIM_ATTEMPTS])
def test_incident_whose_workers_always_die_is_not_claimed_again(db, max_attempts):
    _incidents(db, ("a", 0, "payment"))
    for attempt in range(1, max_attempts + 1):
        (claim,) = claim_incidents(
            db, worker=f"ölen{attempt}", lease=LEASE, max_attempts=max_attempts
        )
        assert claim.attempts == attempt
        _expire(db, "triage_claims")

    assert claim_incidents(db, worker="w", lease=LEASE, max_attempts=max_attempts) == []
    assert _rows(db, "SELECT attempts, gave_up_at FROM triage_claims") == [(max_attempts, None)]
    assert len(list_pending_incidents(db)) == 1


def test_manual_pending_list_ignores_claims(db):
    _incidents(db, ("a", 0, "payment"))
    claim_incidents(db, worker="w", lease=LEASE)

    assert len(list_pending_incidents(db)) == 1
