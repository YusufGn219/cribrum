"""Triyaj akışı: güvenlik kontrolleri ve kayıt. Model sahtedir; veritabanı `_test`."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from cribrum.config import LLMSettings
from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.grouping import group_signals
from cribrum.llm import (
    Completion,
    LLMEmptyAnswerError,
    LLMHTTPError,
    LLMInvalidResponseError,
    LLMRequestError,
    LLMTimeoutError,
    LLMTransportError,
    LLMTruncatedError,
    LLMUnreachableError,
)
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.store import insert_raw, insert_signal, list_pending_incidents
from cribrum.triage import Outcome, PackRouter, Skipped, TriageStoppedError, triage_incidents
from model_support import fill_urgent

LLM = LLMSettings(base_url="http://llm.test/v1", model="m/test", timeout_seconds=5)
T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
APP_LOG = "synthetic-app_log"
URGENT = "db-primary: no space left on device"


@pytest.fixture(scope="module")
def router() -> PackRouter:
    return PackRouter({name: load_pack(name) for name in PACK_NAMES})


def add_signal(
    conn,
    number: int,
    title: str = "db-primary: no space left on device",
    *,
    body: str = "Diskte boş alan kalmadı, dosya yazılamıyor.",
    source_id: str = APP_LOG,
    kind: str = "error",
    entity: str = "unknown",
    source_type: str = "app_log",
    minutes: float | None = None,
) -> str:
    """Varlık bilinmiyorsa her sinyal ayrı olay olur. Zaman: `number` saat ya da `minutes`."""
    raw = RawRecord(source_id=source_id, content=f"r{number}", received_at=T0)
    at = T0 + (timedelta(hours=number) if minutes is None else timedelta(minutes=minutes))
    signal = Signal(
        raw_ref=raw.raw_id,
        source_id=source_id,
        source_type=source_type,
        received_at=at,
        kind=kind,
        entity=entity,
        title=title,
        body=body,
        confidence=1.0,
        provenance=Provenance(adapter="app_log", adapter_version="1.0", method="deterministic"),
    )
    insert_raw(conn, raw)
    insert_signal(conn, signal)
    conn.commit()
    group_signals(conn)
    return signal.id


def answer(**changes) -> str:
    value = {"signals": ["S1"], "runbook_id": "SAAS-04"}
    return json.dumps({**value, **changes})


class FakeLLM:
    """Sırayla verilen yanıtları döndürür ya da hataları fırlatır."""

    def __init__(self, conn, *replies):
        self.conn = conn
        self.replies = list(replies)
        self.prompts: list[str] = []

    def __call__(self, settings, prompt, *, max_tokens, response_format):
        # Model çalışırken açık işlem olmamalı.
        assert self.conn.info.transaction_status.name == "IDLE"
        assert settings is LLM and max_tokens == 400
        assert response_format["type"] == "json_schema"
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return Completion(fill_urgent(reply, response_format), "stop", 100, 20, 0.5)


def run(conn, router, fake, **options):
    incidents = list_pending_incidents(conn)
    return list(triage_incidents(conn, incidents, router, LLM, complete_fn=fake, **options))


def row_of(conn, signal_id: str) -> dict:
    (row,) = [r for r in rows(conn) if signal_id in r["signal_ids"]]
    return row


def rows(conn) -> list[dict]:
    with conn.transaction():
        cursor = conn.execute("SELECT * FROM triage_results ORDER BY id")
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def pending(conn) -> int:
    return len(list_pending_incidents(conn))


def test_suggestion_takes_the_action_from_the_card(db, router):
    title = "db-primary: no space left on device, ayse@example.com"
    signal_id = add_signal(db, 1, title)
    fake = FakeLLM(db, answer(summary="sorun yok", priority="bilgi", action="rm -rf /"))

    (outcome,) = run(db, router, fake)

    (row,) = rows(db)
    card = next(r for r in load_pack("saas").runbooks if r.id == "SAAS-04")
    assert (row["status"], row["escalation_reason"]) == ("suggested", None)
    assert (row["pack"], row["pack_method"], row["runbook_id"]) == ("saas", "source", "SAAS-04")
    assert row["suggested_action"] == card.action
    assert row["summary"] == "db-primary: no space left on device, [email]"
    assert (row["priority"], row["priority_source"]) == ("acil", "phrase")
    assert row["urgency_evidence"] == "machine"
    assert row["signal_ids"] == row["cited_signal_ids"] == [signal_id]
    assert [c["runbook_id"] for c in row["candidates"]] == ["SAAS-04"]
    assert (row["model"], row["attempts"]) == ("m/test", 1)
    assert (row["duration_seconds"], row["prompt_tokens"], row["completion_tokens"]) == (
        0.5,
        100,
        20,
    )
    assert outcome.saved.triage_closed and pending(db) == 0


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"runbook_id": "SAAS-99"}, "unknown_runbook"),
        # Gerçek bir kart ama aday değil.
        ({"runbook_id": "SAAS-01"}, "unknown_runbook"),
        ({"signals": ["S1", "S7"]}, "unknown_signal"),
        ({"signals": ["S7"], "runbook_id": "EF-01"}, "unknown_runbook"),
    ],
)
def test_invented_card_or_signal_escalates_without_retry(db, router, changes, reason):
    add_signal(db, 1)
    fake = FakeLLM(db, answer(**changes))

    run(db, router, fake)

    (row,) = rows(db)
    assert (row["status"], row["escalation_reason"]) == ("escalated", reason)
    assert row["suggested_action"] is None
    assert row["attempts"] == 1 and len(fake.prompts) == 1


def test_unknown_signal_is_stored_as_the_model_said_it(db, router):
    signal_id = add_signal(db, 1)

    run(db, router, FakeLLM(db, answer(signals=["S1", "S9"])))

    assert rows(db)[0]["cited_signal_ids"] == [signal_id, "S9"]


@pytest.mark.parametrize(
    "bad",
    [
        "bozuk",
        answer(signals=[]),
        # Desene uymayan serbest metin kayda geçmez: yanıt geçersizdir.
        answer(signals=["S1", "uydurma"]),
        answer(runbook_id="NONE"),
        answer(runbook_id="SAAS-04; rm -rf /"),
        answer(signals=["S1"] * 9),
        LLMTruncatedError("cut", "length"),
        LLMEmptyAnswerError("empty"),
    ],
)
def test_bad_answer_is_retried_once(db, router, bad):
    add_signal(db, 1)
    fake = FakeLLM(db, bad, answer())

    run(db, router, fake)

    (row,) = rows(db)
    assert (row["status"], row["attempts"]) == ("suggested", 2)
    assert fake.prompts[1].startswith(fake.prompts[0]) and fake.prompts[1] != fake.prompts[0]


@pytest.mark.parametrize(
    ("replies", "tokens"),
    [
        (("bozuk", "yine bozuk"), 200),
        ((LLMTruncatedError("cut", "length"), LLMTruncatedError("cut", "length")), None),
    ],
)
def test_two_bad_answers_mean_invalid_output(db, router, replies, tokens):
    add_signal(db, 1)

    run(db, router, FakeLLM(db, *replies))

    (row,) = rows(db)
    assert (row["status"], row["escalation_reason"]) == ("escalated", "invalid_output")
    assert (row["attempts"], row["prompt_tokens"]) == (2, tokens)
    # Kod önceliği ve başlık özeti yükseltilen sonuçta da saklanır.
    assert (row["priority"], row["priority_source"]) == ("acil", "phrase")
    assert row["summary"] == "db-primary: no space left on device"
    assert pending(db) == 0


def test_no_procedure_does_not_call_the_model(db, router):
    add_signal(db, 1, "yarın öğle yemeği", body="ne yiyelim", source_id="other")

    run(db, router, FakeLLM(db))

    (row,) = rows(db)
    assert (row["escalation_reason"], row["pack_method"], row["pack"]) == (
        "no_procedure",
        "none",
        None,
    )
    assert (row["attempts"], row["model"], row["prompt_tokens"]) == (0, None, None)


def test_recognized_source_without_a_card_is_no_procedure(db, router):
    add_signal(db, 1, "yarın öğle yemeği", body="ne yiyelim")

    run(db, router, FakeLLM(db))

    (row,) = rows(db)
    assert (row["escalation_reason"], row["pack_method"], row["pack"]) == (
        "no_procedure",
        "source",
        "saas",
    )


def _no_card_user_text(db, number=1, **options):
    options = {"kind": "complaint", "source_type": "support_form"} | options
    return add_signal(
        db, number, "yarın öğle yemeği", body="ne yiyelim", source_id="other", **options
    )


def test_user_text_without_a_card_is_only_asked_whether_it_is_urgent(db, router):
    _no_card_user_text(db)
    fake = FakeLLM(db, "{}")

    run(db, router, fake)

    (row,) = rows(db)
    assert (row["escalation_reason"], row["runbook_id"], row["attempts"]) == (
        "no_procedure",
        None,
        1,
    )
    assert (row["priority"], row["priority_source"]) == ("izle", "kind")
    assert row["model"] is not None
    (prompt,) = fake.prompts
    assert "Kartlar:" not in prompt and '"urgent"' in prompt


def test_urgent_user_text_without_a_card_is_raised_and_goes_to_a_human(db, router):
    signal = _no_card_user_text(db)

    run(db, router, FakeLLM(db, json.dumps({"urgent": {"S1": True}})))

    row = row_of(db, signal)
    assert (row["status"], row["escalation_reason"]) == ("escalated", "model_urgent")
    assert (row["priority"], row["priority_source"]) == ("acil", "model_urgent")
    assert (row["runbook_id"], row["suggested_action"], row["urgency_evidence"]) == (
        None,
        None,
        "unverified",
    )


def test_ambiguous_pack_with_a_code_urgent_keeps_its_reason_and_still_asks(db, router):
    first = add_signal(db, 1)
    with db.transaction():
        db.execute("UPDATE signals SET entity = 'payment' WHERE id = %s", (first,))
    raw = RawRecord(source_id="github:furkankadioglu/efatura", content="g", received_at=T0)
    insert_raw(db, raw)
    insert_signal(
        db,
        Signal(
            raw_ref=raw.raw_id,
            source_id=raw.source_id,
            source_type="issue_tracker",
            received_at=T0 + timedelta(hours=1, minutes=1),
            entity="payment",
            title="Fatura imzalanamıyor",
            confidence=1.0,
            provenance=Provenance(adapter="x", adapter_version="1.0", method="deterministic"),
        ),
    )
    db.commit()
    group_signals(db)

    # S1 makine kaydı (sorulmaz), S2 kullanıcı yazısı.
    run(db, router, FakeLLM(db, json.dumps({"urgent": {"S2": True}})))

    # Makine kaydı zaten kodla acil: öncelik kaynağı kod kalır, neden `ambiguous_pack` kalır;
    # model yine de sorulmuştur (kullanıcı yazısı için).
    (row,) = rows(db)
    assert (row["pack_method"], row["escalation_reason"], row["priority"]) == (
        "ambiguous",
        "ambiguous_pack",
        "acil",
    )
    assert row["priority_source"] != "model_urgent" and row["attempts"] == 1


def test_unusable_urgent_answer_keeps_the_card_less_escalation(db, router):
    _no_card_user_text(db)
    fake = FakeLLM(db, "bozuk", "yine bozuk")

    run(db, router, fake)

    (row,) = rows(db)
    assert (row["escalation_reason"], row["attempts"], row["priority"]) == (
        "no_procedure",
        2,
        "izle",
    )


def test_ambiguous_pack_asks_only_the_urgent_question(db, router):
    first = add_signal(db, 1)
    with db.transaction():
        db.execute("UPDATE signals SET entity = 'payment' WHERE id = %s", (first,))
    raw = RawRecord(source_id="github:furkankadioglu/efatura", content="g", received_at=T0)
    insert_raw(db, raw)
    insert_signal(
        db,
        Signal(
            raw_ref=raw.raw_id,
            source_id=raw.source_id,
            source_type="issue_tracker",
            received_at=T0 + timedelta(hours=1, minutes=1),
            entity="payment",
            title="Fatura imzalanamıyor",
            confidence=1.0,
            provenance=Provenance(adapter="x", adapter_version="1.0", method="deterministic"),
        ),
    )
    db.commit()
    group_signals(db)

    run(db, router, FakeLLM(db, "{}"))

    (row,) = rows(db)
    assert (row["escalation_reason"], row["pack_method"], row["pack"]) == (
        "ambiguous_pack",
        "ambiguous",
        None,
    )
    assert len(row["signal_ids"]) == 2 and row["attempts"] == 1
    assert set(row["pack_scores"]) == set(PACK_NAMES)


def test_forced_pack_is_recorded(db, router):
    add_signal(db, 1)

    run(db, router, FakeLLM(db), forced_pack="efatura")

    assert (rows(db)[0]["pack"], rows(db)[0]["pack_method"]) == ("efatura", "forced")


@pytest.mark.parametrize(
    "error",
    [
        LLMUnreachableError("down"),
        LLMTransportError("cut"),
        LLMHTTPError("bad", 500),
        LLMHTTPError("bad", 503),
        # Model bulunamadı: her istek aynı hatayı alır.
        LLMHTTPError("bad", 404),
        LLMHTTPError("bad", 401),
    ],
)
def test_server_wide_error_stops_the_run(db, router, error):
    add_signal(db, 1)
    add_signal(db, 2)
    add_signal(db, 3)

    with pytest.raises(type(error)):
        run(db, router, FakeLLM(db, answer(), error))

    assert len(rows(db)) == 1
    assert pending(db) == 2


@pytest.mark.parametrize(
    ("error", "label"),
    [
        (LLMTimeoutError("slow"), "LLMTimeoutError"),
        (LLMHTTPError("bad", 400), "LLMHTTPError 400"),
        (LLMHTTPError("big", 413), "LLMHTTPError 413"),
        (LLMInvalidResponseError("x"), "LLMInvalidResponseError"),
        (LLMRequestError("x"), "LLMRequestError"),
    ],
)
def test_request_error_skips_only_that_incident(db, router, error, label):
    first = add_signal(db, 1)
    add_signal(db, 2)
    third = add_signal(db, 3)
    fake = FakeLLM(db, answer(), error, answer())

    outcomes = run(db, router, fake)

    assert [type(o) for o in outcomes] == [Outcome, Skipped, Outcome]
    assert outcomes[1].error == label
    assert [r["signal_ids"] for r in rows(db)] == [[first], [third]]
    # Atlanan olay beklemede kalır; sonraki koşu yeniden dener.
    (left,) = list_pending_incidents(db)
    assert left.id == outcomes[1].incident.id


def test_request_error_on_the_second_attempt_skips_too(db, router):
    add_signal(db, 1)
    fake = FakeLLM(db, "bozuk", LLMTimeoutError("slow"))

    (outcome,) = run(db, router, fake)

    assert isinstance(outcome, Skipped) and len(fake.prompts) == 2
    assert rows(db) == [] and pending(db) == 1


def test_many_skips_in_a_row_stop_the_run(db, router):
    for number in range(1, 8):
        add_signal(db, number)
    errors = [LLMTimeoutError("slow")] * 5
    seen = []

    with pytest.raises(TriageStoppedError, match="5 incidents in a row"):
        incidents = list_pending_incidents(db)
        fake = FakeLLM(db, answer(), *errors)
        seen.extend(triage_incidents(db, incidents, router, LLM, complete_fn=fake))

    assert [type(o) for o in seen] == [Outcome, *[Skipped] * 5]
    assert len(rows(db)) == 1 and pending(db) == 6


def test_uncalled_result_does_not_reset_the_skip_count(db, router):
    for number in range(1, 7):
        add_signal(db, number)
    # Aday kartı olmayan olay modele gitmez.
    add_signal(db, 99, "yarın öğle yemeği", body="ne yiyelim", minutes=150)

    with pytest.raises(TriageStoppedError):
        run(db, router, FakeLLM(db, *[LLMTimeoutError("slow")] * 5))

    assert [r["escalation_reason"] for r in rows(db)] == ["no_procedure"]


def test_a_result_resets_the_skip_count(db, router):
    for number in range(1, 11):
        add_signal(db, number)
    slow = LLMTimeoutError("slow")
    fake = FakeLLM(db, *[slow] * 4, answer(), *[slow] * 4, answer())

    outcomes = run(db, router, fake)

    assert sum(isinstance(o, Skipped) for o in outcomes) == 8
    assert len(rows(db)) == 2


def test_signals_changed_during_the_call_keep_the_incident_pending(db, router):
    signal_id = add_signal(db, 1)

    def changing(*args, **kwargs):
        with db.transaction():
            db.execute("UPDATE signals SET title = 'değişti' WHERE id = %s", (signal_id,))
        return Completion(answer(), "stop", 1, 1, 0.1)

    (outcome,) = run(db, router, changing)

    assert not outcome.saved.triage_closed
    assert len(rows(db)) == 1 and pending(db) == 1


def test_second_attempt_server_error_writes_nothing(db, router):
    add_signal(db, 1)
    fake = FakeLLM(db, "bozuk", LLMUnreachableError("down"))

    with pytest.raises(LLMUnreachableError):
        run(db, router, fake)

    assert len(fake.prompts) == 2
    assert rows(db) == [] and pending(db) == 1


def test_none_is_rejected_by_the_card_pattern(db, router):
    add_signal(db, 1)

    run(db, router, FakeLLM(db, answer(runbook_id="NONE"), answer(runbook_id="NONE")))

    (row,) = rows(db)
    assert (row["status"], row["escalation_reason"]) == ("escalated", "invalid_output")
    assert (row["attempts"], row["runbook_id"], row["cited_signal_ids"]) == (2, None, [])
    assert (row["priority"], row["priority_source"]) == ("acil", "phrase")
    assert pending(db) == 0


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"kinds": {"S1": "outage"}}, ("acil", "model_kind")),
        # Model tek başına olayı "bilgi" yapamaz.
        ({"kinds": {"S1": "info"}}, ("izle", "model_kind")),
        # Reddedilen yanıtın türü kullanılmaz.
        ({"kinds": {"S1": "outage"}, "runbook_id": "SAAS-99"}, (None, None)),
        ({"kinds": {"S1": "outage"}, "signals": ["S9"]}, (None, None)),
    ],
)
def test_unknown_kind_takes_the_type_from_the_model(db, router, changes, expected):
    add_signal(db, 1, "disk kullanım alarmı tetiklendi", kind="unknown")
    fake = FakeLLM(db, answer(**changes))

    run(db, router, fake)

    (row,) = rows(db)
    assert (row["priority"], row["priority_source"]) == expected
    assert '"kinds": {"S1": "..."}' in fake.prompts[0]


def test_missing_kind_for_an_unknown_signal_is_retried(db, router):
    add_signal(db, 1, "disk kullanım alarmı tetiklendi", kind="unknown")
    # Eski tek `kind` alanı yetmez: her türü bilinmeyen sinyal için ayrı tür istenir.
    replies = answer(kind="warning"), answer(kinds={"S1": "warning"})

    run(db, router, FakeLLM(db, *replies))

    (row,) = rows(db)
    assert (row["status"], row["attempts"], row["priority"]) == ("suggested", 2, "izle")


def test_model_cannot_lower_a_known_signal(db, router):
    add_signal(db, 1, "db-primary: bağlantı havuzu tükendi", entity="database")
    reply = answer(runbook_id="SAAS-02", kinds={"S1": "info"}, priority="bilgi")

    run(db, router, FakeLLM(db, reply))

    (row,) = rows(db)
    assert (row["priority"], row["priority_source"]) == ("acil", "kind")


def _unknown(db, number: int, title: str, minutes: float) -> str:
    """Türü bilinmeyen sinyal; hepsi aynı olayda (`search`), aday kart SAAS-04."""
    title = f"disk kullanım alarmı tetiklendi {title}"
    return add_signal(
        db, number, title, kind="unknown", entity="search", minutes=minutes, body="disk"
    )


def test_each_kind_applies_only_to_its_own_signal_and_its_repeats(db, router):
    # Aynı metinli iki sinyal istemde tek satırdır; model türü ikisine de uygulanır.
    _unknown(db, 1, "a", 0)
    _unknown(db, 2, "a", 1)
    _unknown(db, 3, "b", 2)
    fake = FakeLLM(db, answer(kinds={"S1": "complaint", "S2": "complaint"}))

    run(db, router, fake)

    # Üç şikâyet: mudahale. Tür yalnız temsilciye uygulansaydı iki şikâyet (izle) olurdu.
    (row,) = rows(db)
    assert len(row["signal_ids"]) == 2
    assert (row["priority"], row["priority_source"]) == ("mudahale", "model_kind")
    assert row["urgency_evidence"] is None


def test_one_outage_does_not_make_every_unknown_signal_urgent(db, router):
    _unknown(db, 1, "a", 0)
    _unknown(db, 2, "b", 1)
    fake = FakeLLM(db, answer(kinds={"S1": "info", "S2": "outage"}))

    (outcome,) = run(db, router, fake)

    # Acil yalnız ikinci sinyalden ve yalnız modelin türünden: makine kaynağı olsa da kanıtsız.
    assert (outcome.result.priority, outcome.result.urgency_evidence) == ("acil", "unverified")
    assert outcome.unprompted == 0


def test_unknown_signal_left_out_of_the_prompt_is_counted(db, router):
    signals = [_unknown(db, n, f"{n}", n) for n in range(1, 10)]
    kinds = {f"S{n}": "info" for n in range(1, 9)}

    (outcome,) = run(db, router, FakeLLM(db, answer(kinds=kinds)))

    assert len(outcome.result.signal_ids) == 8 and outcome.signal_count == 9
    assert outcome.unprompted == 1
    assert signals[-1] not in outcome.result.signal_ids
    assert (outcome.result.priority, outcome.result.status) == ("izle", "suggested")


def _user(db, number: int, minutes: float, **options) -> str:
    """Kullanıcı yazısı: başlıktaki ifade önceliği acil yapar."""
    values = {"kind": "complaint", "entity": "database", "source_type": "support_form"}
    return add_signal(db, number, URGENT, minutes=minutes, **{**values, **options})


def _machine(db, number: int, minutes: float, **options) -> str:
    values = {"kind": "error", "entity": "database", "source_type": "app_log"}
    return add_signal(
        db, number, "db-primary: yazma hatası", minutes=minutes, **{**values, **options}
    )


def test_urgent_user_text_without_evidence_is_escalated_but_stays_urgent(db, router):
    signal_id = _user(db, 1, 0)

    (outcome,) = run(db, router, FakeLLM(db, answer()))

    row = row_of(db, signal_id)
    card = next(r for r in load_pack("saas").runbooks if r.id == "SAAS-04")
    assert (row["status"], row["escalation_reason"]) == ("escalated", "unverified_urgent")
    assert (row["priority"], row["urgency_evidence"]) == ("acil", "unverified")
    # Kart ve eylem saklanır.
    assert (row["runbook_id"], row["suggested_action"]) == ("SAAS-04", card.action)
    assert row["cited_signal_ids"] == [signal_id]
    assert outcome.saved.triage_closed


def test_machine_report_in_the_same_incident_verifies(db, router):
    # Kritik olmayan varlık: makine bildirimi kendisi acil değil (mudahale).
    user = _user(db, 1, 0, entity="search")
    _machine(db, 2, 10, entity="search")

    run(db, router, FakeLLM(db, answer()))

    row = row_of(db, user)
    assert (row["status"], row["priority"], row["urgency_evidence"]) == (
        "suggested",
        "acil",
        "verified",
    )


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        # Başka olay (gruplama penceresi 15 dk), aynı varlık, 60 dk içinde.
        ({"minutes": 40}, "verified"),
        ({"minutes": -60}, "verified"),
        ({"minutes": 61}, "unverified"),
        ({"minutes": 40, "entity": "search"}, "unverified"),
        ({"minutes": 40, "kind": "warning"}, "unverified"),
        # Başka kullanıcıların aynı şikâyeti kanıt değildir.
        ({"minutes": 40, "kind": "outage", "source_type": "support_form"}, "unverified"),
        ({"minutes": 40, "kind": "outage", "source_type": "issue_tracker"}, "unverified"),
    ],
)
def test_machine_report_in_another_incident_of_the_same_entity(db, router, machine, expected):
    user = _user(db, 1, 0)
    _machine(db, 2, **machine)
    assert len(list_pending_incidents(db)) == 2

    run(db, router, FakeLLM(db, answer(), answer()))

    assert row_of(db, user)["urgency_evidence"] == expected


def test_unknown_entity_is_not_matched_across_incidents(db, router):
    user = _user(db, 1, 0, entity="unknown")
    _machine(db, 2, 30, entity="unknown")

    run(db, router, FakeLLM(db, answer(), answer()))

    assert row_of(db, user)["urgency_evidence"] == "unverified"


@pytest.mark.parametrize("source_type", ["app_log", "status_page", "support_form"])
def test_urgency_from_the_model_kind_alone_is_unverified(db, router, source_type):
    signal_id = add_signal(
        db,
        1,
        "disk kullanım alarmı tetiklendi",
        body="disk",
        kind="unknown",
        entity="search",
        source_type=source_type,
    )

    run(db, router, FakeLLM(db, answer(kinds={"S1": "outage"})))

    row = row_of(db, signal_id)
    assert (row["priority"], row["priority_source"]) == ("acil", "model_kind")
    assert (row["status"], row["escalation_reason"], row["urgency_evidence"]) == (
        "escalated",
        "unverified_urgent",
        "unverified",
    )


def test_model_typed_machine_signal_is_verified_by_another_incident(db, router):
    signal_id = _unknown(db, 1, "a", 0)
    # Başka olay, aynı varlık, 60 dk içinde.
    _machine(db, 2, 40, entity="search")
    assert len(list_pending_incidents(db)) == 2

    run(db, router, FakeLLM(db, answer(kinds={"S1": "outage"}), answer()))

    row = row_of(db, signal_id)
    assert (row["priority"], row["urgency_evidence"]) == ("acil", "verified")


def test_code_urgent_machine_signal_keeps_machine_beside_a_model_typed_one(db, router):
    signal_id = _unknown(db, 1, "a", 0)
    _machine(db, 2, 1, entity="search", kind="outage")

    # İstemde kaynağın outage dediği sinyal S1, türü bilinmeyen S2.
    run(db, router, FakeLLM(db, answer(kinds={"S2": "outage"})))

    row = row_of(db, signal_id)
    assert len(row["signal_ids"]) == 2
    assert (row["status"], row["urgency_evidence"]) == ("suggested", "machine")


def test_other_escalation_reason_is_kept_with_the_evidence(db, router):
    signal_id = _user(db, 1, 0)

    run(db, router, FakeLLM(db, answer(runbook_id="SAAS-99")))

    row = row_of(db, signal_id)
    assert (row["escalation_reason"], row["urgency_evidence"]) == ("unknown_runbook", "unverified")
    assert row["suggested_action"] is None


def test_card_less_escalation_records_the_evidence(db, router):
    user = add_signal(
        db,
        1,
        "yarın öğle yemeği",
        body="ne yiyelim",
        source_id="other",
        kind="outage",
        source_type="support_form",
    )

    run(db, router, FakeLLM(db, "{}"))

    row = row_of(db, user)
    assert (row["escalation_reason"], row["attempts"]) == ("no_procedure", 1)
    assert (row["priority"], row["urgency_evidence"]) == ("acil", "unverified")


def test_uncalled_escalation_keeps_the_code_priority(db, router):
    add_signal(db, 1, "yarın öğle yemeği", body="ne yiyelim", source_id="other", kind="outage")

    run(db, router, FakeLLM(db))

    (row,) = rows(db)
    assert (row["escalation_reason"], row["attempts"]) == ("no_procedure", 0)
    assert (row["priority"], row["priority_source"]) == ("acil", "kind")
    assert row["urgency_evidence"] == "machine"
    assert row["summary"] == "yarın öğle yemeği"


def test_control_characters_in_titles_are_removed(db, router):
    add_signal(db, 1, "disk\n\x1b[31m dolu\u202e\u200b \x07son")

    run(db, router, FakeLLM(db, answer()))

    assert rows(db)[0]["summary"] == "disk [31m dolu son"


def test_title_with_only_invisible_characters_still_gives_a_suggestion(db, router):
    add_signal(db, 1, "\u200b\u200b")

    run(db, router, FakeLLM(db, answer()))

    (row,) = rows(db)
    assert (row["status"], row["summary"]) == ("suggested", "(okunabilir başlık yok)")


def _login_complaint(db, **changes) -> str:
    """Hiçbir kod kuralının acil demediği şikâyet; kart adayı giriş sorunudur."""
    values = {"source_type": "support_form", "kind": "complaint", **changes}
    return add_signal(
        db, 1, "Giriş yapamıyoruz", body="Şifre kabul edilmiyor, oturum açılamıyor", **values
    )


def test_model_urgent_raises_a_complaint_and_waits_for_a_human(db, router):
    _login_complaint(db)

    run(db, router, FakeLLM(db, answer(runbook_id="SAAS-07", urgent={"S1": True})))

    (row,) = rows(db)
    assert (row["priority"], row["priority_source"]) == ("acil", "model_urgent")
    assert (row["urgency_evidence"], row["status"]) == ("unverified", "escalated")
    assert row["escalation_reason"] == "model_urgent"
    # Kart ve eylem nöbetçiye yine gösterilir.
    assert (row["runbook_id"], row["suggested_action"] is not None) == ("SAAS-07", True)


def test_model_urgent_goes_to_a_human_even_when_a_machine_report_verifies_it(db, router):
    _login_complaint(db, entity="search", minutes=0)
    _machine(db, 2, 10, entity="search")
    assert len(list_pending_incidents(db)) == 1

    # Kısa adlar öneme göre verilir: makine hatası S1, şikâyet S2.
    run(db, router, FakeLLM(db, answer(runbook_id="SAAS-07", urgent={"S2": True})))

    (row,) = rows(db)
    assert (row["priority"], row["priority_source"]) == ("acil", "model_urgent")
    # Kanıt bulundu ve yazıldı, ama öncelik modelin yargısından geldiği için insana gider.
    assert (row["urgency_evidence"], row["status"]) == ("verified", "escalated")
    assert row["escalation_reason"] == "model_urgent"


def test_code_urgent_stays_a_suggestion_when_the_model_agrees(db, router):
    # Kod kuralı zaten acil diyor (ifade listesi): model de "evet" derse kaynak kod kalır.
    signal_id = add_signal(db, 1, URGENT, source_type="app_log", kind="error")

    run(db, router, FakeLLM(db, answer()))

    row = row_of(db, signal_id)
    assert (row["priority_source"], row["urgency_evidence"], row["status"]) == (
        "phrase",
        "machine",
        "suggested",
    )


def test_urgency_of_a_rejected_answer_is_ignored(db, router):
    _login_complaint(db)

    run(db, router, FakeLLM(db, answer(runbook_id="SAAS-99", urgent={"S1": True})))

    (row,) = rows(db)
    assert row["escalation_reason"] == "unknown_runbook"
    assert row["priority_source"] != "model_urgent"
