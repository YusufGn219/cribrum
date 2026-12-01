"""LLM yedeği koşusu: sinyal alanları, kanıt kuralı, hata sınıfları, sayfalama, kilitsizlik,
tutarsız satır ve sınırlı okuma.

Model sahtedir; veritabanı `_test`.
"""

import json
from datetime import UTC, datetime

import psycopg
import pytest

from cribrum.config import LLMSettings
from cribrum.core import kinds
from cribrum.core.adapter import Rejected
from cribrum.core.entities import EntityMap
from cribrum.core.evidence import MACHINE_SOURCE_TYPES, is_machine
from cribrum.core.priority import PriorityRules
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.fallback import (
    SOURCE_TYPE,
    FallbackStoppedError,
    process_record,
    run_fallback,
)
from cribrum.fallback import prompt as fallback_prompt
from cribrum.fallback import run as fallback_run
from cribrum.grouping import group_signals
from cribrum.llm import (
    Completion,
    LLMHTTPError,
    LLMInvalidResponseError,
    LLMTimeoutError,
    LLMTruncatedError,
    LLMUnreachableError,
)
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.store import (
    insert_quarantine,
    insert_raw,
    insert_signal,
    list_pending_incidents,
    load_incident_signals,
    lock_unresolved_quarantine,
    read_unresolved_quarantine,
)
from cribrum.triage import PackRouter, triage_incidents
from db_support import connect_test_db

LLM = LLMSettings(base_url="http://llm.test/v1", model="m/test-model", timeout_seconds=5)
RECEIVED = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
ENTITIES = EntityMap.load()


class FakeModel:
    """Sıradaki yanıtı verir; istemleri ve bağlantının durumunu kaydeder."""

    def __init__(self, *replies, conn=None, check=None):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.conn = conn
        self.check = check

    def __call__(self, settings, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.conn is not None:
            assert self.conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        if self.check is not None:
            self.check()
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return Completion(text, "stop", 100, 5, 0.25)


def _quarantine(
    conn, content: str, *, adapter: str | None = None, reason="no_adapter", at=RECEIVED
) -> RawRecord:
    raw = RawRecord(source_id="synthetic-test", content=content, received_at=at)
    with conn.transaction():
        insert_raw(conn, raw)
        insert_quarantine(conn, Rejected(raw.raw_id, reason, "tanınmadı", adapter))
    return raw


def _rows(conn, query: str, *params) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query, params).fetchall()


def _unresolved(conn) -> list[str]:
    return [r[0] for r in _rows(conn, "SELECT raw_id FROM quarantine WHERE resolved_at IS NULL")]


def _only(conn):
    (record,) = read_unresolved_quarantine(conn, limit=10)
    return record


def test_model_picks_the_title_and_code_fills_the_rest(db):
    _quarantine(
        db,
        'level=error svc=payment-svc msg="ödeme alınamadı: upstream 503" user=ali@example.com',
        adapter="app_log",
        reason="parse_error",
    )
    model = FakeModel({"satir": 3}, conn=db)

    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "resolved" and outcome.candidate == 3
    assert (outcome.candidates, outcome.attempts) == (3, 1)
    signal = outcome.signal
    assert signal.title == "ödeme alınamadı: upstream 503"
    assert signal.kind == kinds.UNKNOWN
    assert signal.source_type == SOURCE_TYPE and not is_machine(signal.source_type)
    assert signal.entity == "payment"  # takma ad tablosundan
    assert signal.occurred_at is None
    assert signal.confidence == fallback_run.CONFIDENCE < 0.5
    assert signal.provenance == Provenance(
        adapter="llm_fallback",
        adapter_version=fallback_run.ADAPTER_VERSION,
        method="llm_fallback",
        model="m/test-model",
    )
    assert signal.attributes["quarantine_adapter"] == "app_log"
    assert "ali@" not in signal.body and "[email]" in signal.body
    assert "ali@" not in model.prompts[0]
    (stored,) = _rows(db, "SELECT kind, source_type, title, provenance->>'method' FROM signals")
    assert stored == ("unknown", "unknown", "ödeme alınamadı: upstream 503", "llm_fallback")
    assert _unresolved(db) == []


def test_source_type_is_never_a_machine_source():
    assert SOURCE_TYPE not in MACHINE_SOURCE_TYPES
    assert SOURCE_TYPE not in ("app_log", "status_page")


def test_kind_the_record_or_the_model_claims_is_not_written(db):
    _quarantine(db, json.dumps({"kind": "outage", "message": "Sistem tamamen çöktü"}))
    model = FakeModel({"satir": 1, "kind": "outage", "tur": "outage"})

    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "resolved"
    assert outcome.signal.kind == "unknown"
    assert outcome.signal.title == "outage"  # yalnız seçilen satırın metni


def test_urgent_text_from_a_fallback_signal_is_not_machine_evidence(db):
    """Makine kaynağının adaptöründen düşen kayıt bile kanıt sayılmaz: model 'outage' dese
    de acil sonuç doğrulanmamış diye insana yükselir."""
    _quarantine(db, "db-primary disk dolu, yazma durdu", adapter="app_log", reason="parse_error")
    process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=FakeModel({"satir": 1}))
    group_signals(db)
    (incident,) = list_pending_incidents(db)
    router = PackRouter({name: load_pack(name) for name in PACK_NAMES})
    answer = {
        "signals": ["S1"],
        "runbook_id": "SAAS-04",
        "kinds": {"S1": "outage"},
        # Tanınmayan kaynak türü kullanıcı yazısı sayılır: acil yargısı da istenir.
        "urgent": {"S1": False},
    }
    triage_model = FakeModel(answer)

    (outcome,) = triage_incidents(
        db,
        [incident],
        router,
        LLM,
        forced_pack="saas",
        rules=PriorityRules.load(),
        complete_fn=triage_model,
    )

    (signal,) = load_incident_signals(db, incident.id)
    assert (signal.source_type, signal.kind) == ("unknown", "unknown")
    assert outcome.result.priority == "acil"
    assert outcome.result.urgency_evidence == "unverified"
    assert outcome.result.escalation_reason == "unverified_urgent"


def test_invalid_answer_is_retried_once(db):
    _quarantine(db, "Ödeme hatası\nikinci satır burada")
    model = FakeModel({"satir": 9}, {"satir": 2})

    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "resolved" and outcome.attempts == 2
    assert outcome.signal.title == "ikinci satır burada"
    assert "geçerli değildi" in model.prompts[1]
    assert outcome.prompt_tokens == 200 and outcome.duration_seconds == 0.5


@pytest.mark.parametrize(
    "first", ["bozuk", {"title": "uydurma"}, LLMTruncatedError("kesik", "length")]
)
def test_twice_invalid_answer_leaves_the_record_untouched(db, first):
    raw = _quarantine(db, "Ödeme hatası")
    before = _rows(db, "SELECT xmin::text, resolved_at FROM quarantine")

    model = FakeModel(first, {"satir": 0})
    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "invalid_output" and outcome.signal is None
    assert _rows(db, "SELECT xmin::text, resolved_at FROM quarantine") == before
    assert _unresolved(db) == [raw.raw_id]
    assert _rows(db, "SELECT count(*) FROM signals") == [(0,)]


@pytest.mark.parametrize("content", ["", "   ", "\x01\x02\x03\x04ab", "2026-11-30 #4711"])
def test_unreadable_record_is_not_sent_to_the_model(db, content):
    raw = _quarantine(db, content)
    model = FakeModel()

    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "unreadable" and outcome.attempts == 0
    assert model.prompts == []
    assert _unresolved(db) == [raw.raw_id]


@pytest.mark.parametrize(
    "error",
    [
        LLMTimeoutError("süre"),
        LLMInvalidResponseError("bozuk"),
        LLMHTTPError("büyük", 413),
        LLMHTTPError("geçersiz", 400),
    ],
)
def test_request_error_skips_the_record(db, error):
    raw = _quarantine(db, "Ödeme hatası")

    outcome = process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=FakeModel(error))

    assert outcome.status == "skipped"
    assert outcome.detail.startswith(type(error).__name__)
    assert _unresolved(db) == [raw.raw_id]


@pytest.mark.parametrize("error", [LLMUnreachableError("yok"), LLMHTTPError("sunucu", 503)])
def test_server_wide_error_goes_to_the_caller(db, error):
    raw = _quarantine(db, "Ödeme hatası")

    with pytest.raises(type(error)):
        process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=FakeModel(error))

    assert _unresolved(db) == [raw.raw_id]


def test_record_resolved_meanwhile_gets_no_second_signal(db, db_url):
    raw = _quarantine(db, "Ödeme hatası")
    record = _only(db)

    def resolve_elsewhere() -> None:
        with connect_test_db(db_url) as other, other.transaction():
            deterministic = Provenance(adapter="t", adapter_version="1.0", method="deterministic")
            insert_signal(
                other,
                Signal(
                    raw_ref=raw.raw_id,
                    source_id=raw.source_id,
                    source_type="support_form",
                    received_at=RECEIVED,
                    title="deterministik",
                    confidence=1.0,
                    provenance=deterministic,
                ),
            )
            other.execute("UPDATE quarantine SET resolved_at = now()")

    model = FakeModel({"satir": 1}, check=resolve_elsewhere)
    outcome = process_record(db, record, LLM, entities=ENTITIES, complete_fn=model)

    assert outcome.status == "already_resolved"
    assert _rows(db, "SELECT title FROM signals") == [("deterministik",)]


def test_no_lock_is_held_while_the_model_runs(db, db_url):
    _quarantine(db, "Ödeme hatası")

    def lock_from_another_connection() -> None:
        with connect_test_db(db_url) as other, other.transaction():
            other.execute("SET LOCAL lock_timeout = '1s'")
            assert len(lock_unresolved_quarantine(other)) == 1

    model = FakeModel({"satir": 1}, conn=db, check=lock_from_another_connection)
    assert process_record(db, _only(db), LLM, entities=ENTITIES, complete_fn=model).status == (
        "resolved"
    )


def test_open_transaction_is_refused_before_the_model_is_called(db):
    _quarantine(db, "Ödeme hatası")
    record = _only(db)
    db.execute("SELECT 1")  # örtük işlem açar
    model = FakeModel({"satir": 1})

    with pytest.raises(RuntimeError, match="idle connection"):
        process_record(db, record, LLM, entities=ENTITIES, complete_fn=model)
    assert model.prompts == []


def test_unstorable_signal_leaves_the_record_in_quarantine(db, monkeypatch):
    raw = _quarantine(db, "Ödeme hatası")

    def refuse(conn, signal):
        raise psycopg.DataError("saklanamaz")

    monkeypatch.setattr(fallback_run, "save_llm_fallback_signal", refuse)
    outcome = process_record(
        db, _only(db), LLM, entities=ENTITIES, complete_fn=FakeModel({"satir": 1})
    )

    assert outcome.status == "unstorable"
    assert _unresolved(db) == [raw.raw_id]


def test_failed_records_do_not_block_the_ones_after_them(db):
    first = _quarantine(db, "", at=RECEIVED)
    second = _quarantine(db, "Bozuk yanıt alan kayıt")
    third = _quarantine(db, "Çözülecek kayıt burada")
    model = FakeModel("bozuk", "bozuk", {"satir": 1})

    outcomes = list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=model, page_size=1))

    assert [o.status for o in outcomes] == ["unreadable", "invalid_output", "resolved"]
    assert [o.record.raw_id for o in outcomes] == [first.raw_id, second.raw_id, third.raw_id]
    assert sorted(_unresolved(db)) == sorted([first.raw_id, second.raw_id])


def test_limit_bounds_the_records_examined(db):
    for number in range(4):
        _quarantine(db, f"Kayıt numarası {number} burada")
    model = FakeModel(*[{"satir": 1}] * 4)

    outcomes = list(run_fallback(db, LLM, limit=3, entities=ENTITIES, complete_fn=model))

    assert len(outcomes) == 3 and len(_unresolved(db)) == 1


def test_second_run_changes_nothing(db):
    _quarantine(db, "Ödeme hatası")
    list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=FakeModel({"satir": 1})))
    before = _rows(db, "SELECT xmin::text FROM signals")

    assert list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=FakeModel())) == []
    assert _rows(db, "SELECT xmin::text FROM signals") == before


class AlwaysFails:
    """Her çağrıda aynı hatayı verir; sayısı sınırsız (yanıt listesi tükenmez)."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def __call__(self, settings, prompt, **kwargs):
        self.calls += 1
        raise self.error


def test_consecutive_request_errors_stop_the_run(db, monkeypatch):
    # Kayıt sayısı ve yanıtlar sabitten bağımsız: sabit büyüse de test takılmaz.
    monkeypatch.setattr(fallback_run, "MAX_CONSECUTIVE_SKIPS", 3)
    for number in range(5):
        _quarantine(db, f"Kayıt numarası {number} burada")
    model = AlwaysFails(LLMTimeoutError("süre"))
    seen = []

    with pytest.raises(FallbackStoppedError, match="3 records in a row"):
        for outcome in run_fallback(db, LLM, entities=ENTITIES, complete_fn=model):
            seen.append(outcome.status)

    assert seen == ["skipped"] * 3 and model.calls == 3
    assert len(_unresolved(db)) == 5


def test_inconsistent_row_is_unstorable_and_the_run_goes_on(db):
    """Aynı ham kaydın hem çözülmemiş karantina satırı hem sinyali var: koşu durmaz."""
    broken = _quarantine(db, "Tutarsız kayıt burada")
    with db.transaction():
        insert_signal(
            db,
            Signal(
                raw_ref=broken.raw_id,
                source_id=broken.source_id,
                source_type="support_form",
                received_at=RECEIVED,
                title="önceden yazılmış",
                confidence=1.0,
                provenance=Provenance(adapter="t", adapter_version="1.0", method="deterministic"),
            ),
        )
    good = _quarantine(db, "Sağlam kayıt burada")

    model = FakeModel({"satir": 1}, {"satir": 1})
    first = list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=model))
    # İkinci koşu da durmaz; tutarsız kayıt yine görünür.
    second = list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=FakeModel({"satir": 1})))

    assert [(o.record.raw_id, o.status, o.detail) for o in first] == [
        (broken.raw_id, "unstorable", "UniqueViolation"),
        (good.raw_id, "resolved", None),
    ]
    assert [(o.status, o.detail) for o in second] == [("unstorable", "UniqueViolation")]
    assert _unresolved(db) == [broken.raw_id]
    assert _rows(db, "SELECT title FROM signals WHERE raw_ref = %s", broken.raw_id) == [
        ("önceden yazılmış",)
    ]


def test_long_record_is_read_only_up_to_the_scanned_head(db):
    head = "Baştaki mesaj burada\n"
    raw = _quarantine(db, head + "dolgu " * fallback_prompt.SCAN_CHARS)
    page = read_unresolved_quarantine(db, limit=1, content_chars=fallback_prompt.SCAN_CHARS)
    model = FakeModel({"satir": 1})

    outcome = process_record(db, page[0], LLM, entities=ENTITIES, complete_fn=model)

    assert len(page[0].content) == fallback_prompt.SCAN_CHARS
    assert page[0].content_length == len(raw.content)
    assert outcome.status == "resolved" and outcome.signal.title == "Baştaki mesaj burada"
    assert outcome.signal.raw_ref == raw.raw_id
    (stored,) = _rows(db, "SELECT content FROM raw_records WHERE raw_id = %s", raw.raw_id)
    assert stored == (raw.content,)


def test_run_reads_only_the_scanned_head(db, monkeypatch):
    _quarantine(db, "Baştaki mesaj burada\n" + "dolgu " * fallback_prompt.SCAN_CHARS)
    asked = []
    real = fallback_run.read_unresolved_quarantine

    def spy(conn, **kwargs):
        asked.append(kwargs.get("content_chars"))
        return real(conn, **kwargs)

    monkeypatch.setattr(fallback_run, "read_unresolved_quarantine", spy)
    outcomes = list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=FakeModel({"satir": 1})))

    assert [o.status for o in outcomes] == ["resolved"]
    assert set(asked) == {fallback_prompt.SCAN_CHARS}


def test_unreadable_records_do_not_reset_the_skip_counter(db, monkeypatch):
    monkeypatch.setattr(fallback_run, "MAX_CONSECUTIVE_SKIPS", 2)
    for content in ["Kayıt bir burada", "", "Kayıt iki burada", "Kayıt üç burada"]:
        _quarantine(db, content)
    model = FakeModel(*[LLMTimeoutError("süre")] * 3)
    seen = []

    with pytest.raises(FallbackStoppedError):
        for outcome in run_fallback(db, LLM, entities=ENTITIES, complete_fn=model, page_size=2):
            seen.append(outcome.status)

    assert seen == ["skipped", "unreadable", "skipped"]


def test_an_answer_resets_the_skip_counter(db, monkeypatch):
    monkeypatch.setattr(fallback_run, "MAX_CONSECUTIVE_SKIPS", 2)
    for number in range(4):
        _quarantine(db, f"Kayıt numarası {number} burada")
    error = LLMTimeoutError("süre")
    model = FakeModel(error, {"satir": 1}, error, {"satir": 1})

    statuses = [o.status for o in run_fallback(db, LLM, entities=ENTITIES, complete_fn=model)]

    assert statuses == ["skipped", "resolved", "skipped", "resolved"]


def test_signals_written_before_a_server_error_are_kept(db):
    _quarantine(db, "Birinci kayıt burada")
    _quarantine(db, "İkinci kayıt burada")
    model = FakeModel({"satir": 1}, LLMUnreachableError("yok"))

    with pytest.raises(LLMUnreachableError):
        list(run_fallback(db, LLM, entities=ENTITIES, complete_fn=model))

    assert _rows(db, "SELECT count(*) FROM signals") == [(1,)]
    assert len(_unresolved(db)) == 1


def test_limit_must_be_positive(db):
    with pytest.raises(ValueError, match="limit"):
        list(run_fallback(db, LLM, limit=0, complete_fn=FakeModel()))
