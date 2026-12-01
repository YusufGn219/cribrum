"""Triyaj koşusu: bekleyen olay -> paket -> aday kartlar -> model -> güvenlik -> kayıt.

Kararı kod verir, model yalnız anlam işi yapar:
- Öncelik `core.priority` kurallarından gelir; modelden öncelik istenmez. Model yalnız türü
  bilinmeyen sinyaller için, sinyal başına tür söyler; her tür yalnız o sinyale ve aynı
  metinli tekrarlarına uygulanır. İsteme giremeyen türü bilinmeyen sinyal en az izle sayılır
  (`unprompted`). Öncelik yükseltilen sonuçlarda da saklanır.
- Kullanıcı yazısı olan sinyaller için model ayrıca acil olup olmadığını söyler; "evet" kodda
  o sinyali acile yükseltir (`model_urgent`), "hayır" hiçbir şeyi düşürmez. Önceliği bu yargı
  belirlediyse sonuç kanıt bulunsa da insana yükseltilir (`model_urgent` nedeni); öncelik
  sırası değişmez. Model çağrılmayan ya da yanıtı reddedilen olayda bu yargı yoktur.
- Acil öncelik yalnız kullanıcı yazısından ya da makine sinyaline modelin söylediği türden
  geliyorsa makine kaynağında kanıt aranır (`core.evidence`). Kanıt yoksa öncelik acil kalır,
  sonuç `unverified_urgent` nedeniyle insana yükseltilir; kart ve eylem saklanır. Başka bir
  nedenle zaten yükseltiliyorsa o neden kalır. Kanıt durumu her acil sonuçta yazılır
  (`urgency_evidence`).
- Özet sinyal başlıklarından aynen üretilir (`triage.summary`).
- Reddedilen yanıtın (uydurma kart ya da sinyal) söylediği türler önceliğe katılmaz.

- Aday kart yoksa ya da paket belirsizse kart seçtirilmez, olay insana gider (`no_procedure`,
  `ambiguous_pack`). Kullanıcı yazısı varsa model yalnız acil yargısı verir
  (`build_urgent_prompt`); "evet" öncelik acile çıkarır ve neden `model_urgent` olur. Kullanıcı
  yazısı yoksa model çağrılmaz.
- Önerilen eylem modelden değil seçilen kartın `action` alanından alınır: küçük model komut
  uydurabilir ya da sinyal metnindeki talimata kanabilir; kart metni elle yazılmıştır.
- Model aday olmayan kart (`unknown_runbook`) ya da verilmeyen sinyal (`unknown_signal`)
  söylerse olay insana yükseltilir.
- Bozuk, kesik, boş, şemaya uymayan ya da dayanak sinyali olmayan yanıtta bir kez daha
  denenir; yine bozuksa `invalid_output`.

Model hataları:
- Sunucu çapındaki hata (ulaşılamıyor, aktarım hatası, 5xx, 404 ve listede olmayan diğer
  HTTP kodları) koşuyu durdurur: hata çağırana gider.
- İsteğe özgü hata (zaman aşımı, HTTP 400/413, geçersiz yanıt, istek kurulamadı) yalnız o
  olayı atlar: kayıt yazılmaz, olay beklemede kalır, koşu sürer (`Skipped`). Arada modelden
  yanıt alınmadan `MAX_CONSECUTIVE_SKIPS` olay atlanırsa koşu durur (`TriageStoppedError`);
  modelin çağrılmadığı olaylar sayacı sıfırlamaz.
- Önceki olayların sonuçları her durumda kayıtlı kalır.

- Özet saklanmadan önce kişisel veri maskesinden geçer (kişi adları bulunamaz).
- Model çağrısı sırasında veritabanında açık işlem yoktur.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass

import psycopg

from cribrum.config import LLMSettings
from cribrum.core.evidence import is_machine, urgency_evidence
from cribrum.core.priority import KNOWN_KINDS, PriorityRules
from cribrum.llm import (
    Completion,
    LLMEmptyAnswerError,
    LLMError,
    LLMHTTPError,
    LLMInvalidResponseError,
    LLMReasoningLeakError,
    LLMRequestError,
    LLMTimeoutError,
    LLMTruncatedError,
    complete,
)
from cribrum.store import (
    Candidate,
    EscalationReason,
    IncidentSignal,
    PendingIncident,
    SavedTriage,
    TriageResult,
    find_corroborated_elsewhere,
    load_incident_signals,
    save_triage_result,
)
from cribrum.triage.prompt import (
    MAX_OUTPUT_TOKENS,
    Answer,
    NoteFor,
    Prompt,
    build_prompt,
    build_urgent_prompt,
    parse_answer,
    response_schema,
)
from cribrum.triage.routing import PackRouter, Routing
from cribrum.triage.summary import build_summary

MAX_ATTEMPTS = 2
MAX_CONSECUTIVE_SKIPS = 5
# İsteğin kendisinden kaynaklanan HTTP kodları (geçersiz ya da çok büyük istek).
REQUEST_HTTP_STATUSES = frozenset({400, 413})
# Aynı istem sıcaklık 0'da aynı yanıtı verir; ikinci denemede uyarı eklenir.
_RETRY_NOTE = (
    "\nÖnceki yanıtın geçerli değildi. Yalnız istenen JSON nesnesini, istenen alanlarla ve "
    "en az bir sinyal kimliğiyle yaz.\n"
)
# Yanıtın kendisinden kaynaklanan hatalar; diğer LLM hataları çağırana gider.
_BAD_ANSWER = (LLMTruncatedError, LLMEmptyAnswerError, LLMReasoningLeakError)
_REQUEST_ERRORS = (LLMTimeoutError, LLMInvalidResponseError, LLMRequestError)

Complete = Callable[..., Completion]


class TriageStoppedError(Exception):
    """Art arda çok sayıda olay isteğe özgü model hatasıyla atlandı; koşu durdu."""


@dataclass(frozen=True)
class Outcome:
    incident: PendingIncident
    result: TriageResult
    saved: SavedTriage
    # Olaydaki toplam sinyal sayısı (`result.signal_ids` modele verilenlerdir).
    signal_count: int
    # Türü bilinmeyen, isteme giremediği için en az izle sayılan sinyal sayısı.
    unprompted: int = 0


@dataclass(frozen=True)
class Skipped:
    """İsteğe özgü model hatası yüzünden kaydı yazılmayan, beklemede kalan olay."""

    incident: PendingIncident
    # Hatanın türü (ör. `LLMTimeoutError`, `LLMHTTPError 413`); kayıt metni içermez.
    error: str


def is_request_error(exc: LLMError) -> bool:
    """Hata yalnız bu isteğe mi özgü (olay atlanır), yoksa sunucu çapında mı (koşu durur)."""
    if isinstance(exc, LLMHTTPError):
        return exc.status_code in REQUEST_HTTP_STATUSES
    return isinstance(exc, _REQUEST_ERRORS)


def triage_incidents(
    conn: psycopg.Connection,
    incidents: Sequence[PendingIncident],
    router: PackRouter,
    llm: LLMSettings,
    *,
    forced_pack: str | None = None,
    use_source_labels: bool = True,
    rules: PriorityRules | None = None,
    complete_fn: Complete | None = None,
    urgent_note: NoteFor | None = None,
) -> Iterator[Outcome | Skipped]:
    """Olayları sırayla işler; her sonuç commit edildikten sonra verilir.

    Sinyali kalmamış olay atlanır (hiçbir şey verilmez). `rules` yoksa paketteki öncelik
    kuralları okunur. `urgent_note`: kaynağa özgü acil ipucu çözücüsü
    (`adapters.urgent_note_resolver`); yoksa istemde yalnız genel acil tanımı olur.
    """
    rules = rules or PriorityRules.load()
    consecutive = 0
    for incident in incidents:
        signals = load_incident_signals(conn, incident.id)
        if not signals:
            continue
        routing = router.route(signals, forced=forced_pack, use_source_labels=use_source_labels)
        # Kullanıcı yazıları ve türünü kaynağın söylemediği makine sinyalleri.
        asked = [s for s in signals if not is_machine(s.source_type) or s.kind not in KNOWN_KINDS]
        elsewhere = find_corroborated_elsewhere(conn, incident.id, asked)
        try:
            result, unprompted = _triage(
                incident.id, signals, routing, llm, rules, complete_fn, elsewhere, urgent_note
            )
        except LLMError as exc:
            if not is_request_error(exc):
                raise
            consecutive += 1
            label = type(exc).__name__
            if isinstance(exc, LLMHTTPError):
                label += f" {exc.status_code}"
            yield Skipped(incident, label)
            if consecutive >= MAX_CONSECUTIVE_SKIPS:
                raise TriageStoppedError(
                    f"{consecutive} incidents in a row were skipped after model request "
                    f"errors (last: {label}); stopping"
                ) from None
            continue
        # Yalnız modelin yanıt verdiği sonuç sayacı sıfırlar; çağrısız sonuç (aday kart yok,
        # paket belirsiz) sunucunun durumu hakkında bir şey söylemez.
        if result.attempts:
            consecutive = 0
        saved = save_triage_result(conn, result, signals)
        yield Outcome(incident, result, saved, len(signals), unprompted)


def triage_signals(
    incident_id: str,
    signals: Sequence[IncidentSignal],
    routing: Routing,
    llm: LLMSettings,
    *,
    rules: PriorityRules | None = None,
    complete_fn: Complete | None = None,
    corroborated_elsewhere: Collection[str] = (),
    urgent_note: NoteFor | None = None,
) -> TriageResult:
    """Tek olayın sonucunu üretir; veritabanına dokunmaz. `complete_fn` yoksa `llm.complete`.

    `corroborated_elsewhere`: başka olaylarda kanıtı bulunan sinyallerin kimlikleri
    (`store.find_corroborated_elsewhere`). `urgent_note`: bkz. `triage_incidents`.
    """
    result, _ = _triage(
        incident_id,
        signals,
        routing,
        llm,
        rules or PriorityRules.load(),
        complete_fn,
        corroborated_elsewhere,
        urgent_note,
    )
    return result


def _triage(
    incident_id: str,
    signals: Sequence[IncidentSignal],
    routing: Routing,
    llm: LLMSettings,
    rules: PriorityRules,
    complete_fn: Complete | None,
    elsewhere: Collection[str],
    urgent_note: NoteFor | None = None,
) -> tuple[TriageResult, int]:
    """(sonuç, isteme giremeyen türü bilinmeyen sinyal sayısı)."""
    base = {
        "incident_id": incident_id,
        "pack": routing.pack,
        "pack_method": routing.method,
        "pack_scores": routing.scores,
        "candidates": tuple(Candidate(m.runbook.id, round(m.score, 4)) for m in routing.candidates),
        "summary": build_summary(signals, rules),
    }

    def priority(
        model_kinds: Sequence[str | None] | None = None,
        model_urgent: Sequence[bool] | None = None,
    ) -> dict[str, object]:
        # Olayın tüm sinyalleri üzerinden; modele yalnız bir kısmı verilmiş olsa da.
        assessed = rules.assess(signals, model_kinds=model_kinds, model_urgent=model_urgent)
        if assessed is None:
            return {}
        fields: dict[str, object] = {
            "priority": assessed.priority,
            "priority_source": assessed.source,
        }
        if assessed.priority == "acil":
            fields["urgency_evidence"] = urgency_evidence(
                signals,
                assessed.top,
                by_code=assessed.top_by_code,
                corroborated_elsewhere=elsewhere,
            )
        return fields

    if routing.method == "ambiguous" or not routing.candidates:
        # Kart seçilemez, olay yine insana gider. Ama kullanıcı yazısı varsa model yalnız acil
        # olup olmadığını söyler: kartı bulunamayan acil olay izle olarak kalmamalı.
        reason = "ambiguous_pack" if routing.method == "ambiguous" else "no_procedure"
        asked = build_urgent_prompt(signals, urgent_note)
        fields: dict[str, object] = {
            "signal_ids": tuple(s.id for s in signals),
            "attempts": 0,
        }
        urgent: list[bool] | None = None
        if asked is not None:
            answer, attempts, usage = _ask(llm, asked, complete_fn or complete)
            fields = {
                "signal_ids": tuple(asked.aliases.values()),
                **_call_fields(llm, attempts, usage),
            }
            if answer is not None:
                urgent = _model_urgent(signals, asked, answer)
        judged = priority(None, urgent)
        if judged.get("priority_source") == "model_urgent":
            reason = "model_urgent"
        result = TriageResult(
            **base, **judged, **fields, status="escalated", escalation_reason=reason
        )
        return result, 0

    cards = [match.runbook for match in routing.candidates]
    prompt = build_prompt(signals, cards, urgent_note)
    answer, attempts, usage = _ask(llm, prompt, complete_fn or complete)
    called = {
        **base,
        "signal_ids": tuple(prompt.aliases.values()),
        **_call_fields(llm, attempts, usage),
    }
    if answer is None:
        result = TriageResult(
            **called, **priority(), status="escalated", escalation_reason="invalid_output"
        )
        return result, 0

    card = next((c for c in cards if c.id == answer.runbook_id), None)
    cited = tuple(prompt.aliases.get(alias, alias) for alias in answer.signals)
    if card is None or any(alias not in prompt.aliases for alias in answer.signals):
        # Reddedilen yanıtın söylediği türler önceliğe katılmaz.
        reason = "unknown_runbook" if card is None else "unknown_signal"
        result = TriageResult(
            **called,
            **priority(),
            status="escalated",
            escalation_reason=reason,
            cited_signal_ids=cited,
            runbook_id=answer.runbook_id,
        )
        return result, 0

    model_kinds = _model_kinds(signals, prompt, answer)
    unprompted = sum(
        s.kind not in KNOWN_KINDS and kind is None
        for s, kind in zip(signals, model_kinds, strict=True)
    )
    judged = priority(model_kinds, _model_urgent(signals, prompt, answer))
    # Önceliği modelin acil yargısı belirlediyse kanıt bulunsa da insana gider (kanıt durumu
    # yine yazılır); kanıtsız acilin nedeni ayrıdır.
    reason: EscalationReason | None = None
    if judged.get("priority_source") == "model_urgent":
        reason = "model_urgent"
    elif judged.get("urgency_evidence") == "unverified":
        reason = "unverified_urgent"
    result = TriageResult(
        **called,
        **judged,
        status="escalated" if reason else "suggested",
        escalation_reason=reason,
        cited_signal_ids=cited,
        runbook_id=answer.runbook_id,
        suggested_action=card.action,
    )
    return result, unprompted


def _model_kinds(
    signals: Sequence[IncidentSignal], prompt: Prompt, answer: Answer
) -> list[str | None]:
    """Her sinyal için modelin söylediği tür: yalnız o satırın sinyallerine (tekrarlar dahil)."""
    by_signal = {
        signal_id: answer.kinds[alias]
        for alias, members in prompt.members.items()
        if alias in answer.kinds
        for signal_id in members
    }
    return [None if s.kind in KNOWN_KINDS else by_signal.get(s.id) for s in signals]


def _model_urgent(signals: Sequence[IncidentSignal], prompt: Prompt, answer: Answer) -> list[bool]:
    """Her sinyal için modelin acil yargısı: yalnız sorulan satırların sinyalleri."""
    urgent = {
        signal_id
        for alias, members in prompt.members.items()
        if answer.urgent.get(alias)
        for signal_id in members
    }
    return [s.id in urgent for s in signals]


def _call_fields(llm: LLMSettings, attempts: int, usage: list[Completion]) -> dict[str, object]:
    """Model çağrısının sonuca yazılan alanları: model, deneme sayısı, süre ve belirteçler."""
    return {
        "model": llm.model,
        "attempts": attempts,
        "duration_seconds": sum(u.duration_seconds for u in usage) if usage else None,
        "prompt_tokens": sum(u.prompt_tokens for u in usage) if usage else None,
        "completion_tokens": sum(u.completion_tokens for u in usage) if usage else None,
    }


def _ask(
    llm: LLMSettings, prompt: Prompt, complete_fn: Complete
) -> tuple[Answer | None, int, list[Completion]]:
    """(yanıt ya da `None`, deneme sayısı, tamamlanan çağrılar)."""
    usage: list[Completion] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        text = prompt.text if attempt == 1 else prompt.text + _RETRY_NOTE
        try:
            completion = complete_fn(
                llm,
                text,
                max_tokens=MAX_OUTPUT_TOKENS,
                response_format=response_schema(
                    prompt.kind_aliases, prompt.urgent_aliases, prompt.urgent_only
                ),
            )
        except _BAD_ANSWER:
            continue
        usage.append(completion)
        answer = parse_answer(
            completion.text, prompt.kind_aliases, prompt.urgent_aliases, prompt.urgent_only
        )
        if answer is not None:
            return answer, attempt, usage
    return None, MAX_ATTEMPTS, usage
