"""LLM yedeği koşusu: çözülmemiş karantina kaydı -> adaylar -> model -> doğrulama -> sinyal.

Kararı kod verir, model yalnız başlık satırını seçer (`fallback.prompt`):
- Tür söylenmez: `kind` `unknown` kalır. Kayda yazılan tür kaynağın türü sanılırdı; modelin
  türü kanıt olamaz. Triyaj türü bilinmeyen sinyal için türü zaten sorar.
- Kaynak türü `SOURCE_TYPE` (`unknown`): hiçbir zaman makine kaynağı (`app_log`,
  `status_page`) değildir, kayıt kanıt kuralında kullanıcı yazısı sayılır. Karantinaya
  giren kaydı tanıyan adaptörün adı yalnız özniteliğe yazılır.
- `entity` yalnız koddaki takma ad eşleşmesiyle (`core.entities`), `occurred_at` boş,
  `confidence` düşük sabit, `provenance.method` `llm_fallback` ve model adı.
- Başlık ve gövde maskeli içerikten gelir; ekrana ve hata mesajına içerik yazılmaz.

Model hataları triyajdaki gibidir (`triage.run.is_request_error`):
- Bozuk, kesik, boş ya da şemaya uymayan yanıtta bir kez daha denenir; yine bozuksa kayıt
  karantinada kalır (`invalid_output`), satır değişmez.
- İsteğe özgü hata (zaman aşımı, HTTP 400/413, geçersiz yanıt) yalnız o kaydı atlar
  (`skipped`); art arda `MAX_CONSECUTIVE_SKIPS` kayıt atlanırsa koşu durur
  (`FallbackStoppedError`). Modelin çağrılmadığı kayıtlar sayacı sıfırlamaz.
- Sunucu çapındaki hata çağırana gider: koşu durur, yazılanlar kalır.

Tek kayıt (`process_record`) sürekli çalışan bir işçinin de çağırabileceği biçimdedir:
- Model çağrısı sırasında veritabanında açık işlem ve kilit yoktur; bağlantı boşta olmalıdır.
- Yazma `store.save_llm_fallback_signal` ile tek işlemde; satır bu arada çözülmüşse hiçbir
  şey yazılmaz (`already_resolved`). Aynı kaydı iki kez işlemek veriyi bozmaz.
- Başarısız kayıt sırayı tıkamaz: `run_fallback` `after` imleciyle ilerler.
- Yazılamayan sinyal (Postgres değeri almıyor ya da kayıt tutarsız: aynı ham kaydın hem
  çözülmemiş karantina satırı hem sinyali var) yalnız o kaydı `unstorable` yapar; koşu sürer,
  hata türü `detail`'de görünür. Diğer veritabanı hataları çağırana gider.
- Karantinadan kaydın yalnız baştaki `SCAN_CHARS` karakteri okunur (ham kayıt değişmez).
- Gruplama çağıranın işidir (yazdıktan sonra `grouping.group_signals`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Literal

import psycopg
from psycopg.pq import TransactionStatus

from cribrum.config import LLMSettings
from cribrum.core import kinds
from cribrum.core.entities import EntityMap
from cribrum.core.schema import Provenance, Signal
from cribrum.fallback.prompt import (
    MAX_OUTPUT_TOKENS,
    SCAN_CHARS,
    Prepared,
    Prompt,
    Unreadable,
    build_prompt,
    parse_answer,
    prepare,
    response_schema,
)
from cribrum.llm import (
    Completion,
    LLMEmptyAnswerError,
    LLMError,
    LLMHTTPError,
    LLMReasoningLeakError,
    LLMTruncatedError,
    complete,
)
from cribrum.store import QuarantinedRecord, read_unresolved_quarantine, save_llm_fallback_signal
from cribrum.triage.run import is_request_error

ADAPTER = "llm_fallback"
# İstem ya da aday kuralı değişince artırılır. 1.1: görünmez karakterler maskeden önce atılır.
ADAPTER_VERSION = "1.1"
# Kaynağı bilinmeyen kayıt; makine kaynağı OLAMAZ (kanıt kuralı, testle denetlenir).
SOURCE_TYPE = "unknown"
CONFIDENCE = 0.3
MAX_ATTEMPTS = 2
MAX_CONSECUTIVE_SKIPS = 5
PAGE_SIZE = 50
_RETRY_NOTE = (
    "\nÖnceki yanıtın geçerli değildi. Yalnız istenen JSON nesnesini, listedeki bir "
    'numarayla yaz: {"satir": numara}\n'
)
_BAD_ANSWER = (LLMTruncatedError, LLMEmptyAnswerError, LLMReasoningLeakError)
# Yalnız o kayda özgü yazma hataları: Postgres bir değeri alamıyor ya da kısıt ihlali (ör.
# aynı ham kayda zaten sinyal yazılmış ama karantina satırı çözülmemiş).
_UNSTORABLE = (psycopg.DataError, psycopg.IntegrityError, UnicodeEncodeError)

Complete = Callable[..., Completion]
Status = Literal[
    "resolved", "already_resolved", "unreadable", "invalid_output", "unstorable", "skipped"
]


class FallbackStoppedError(Exception):
    """Art arda çok sayıda kayıt isteğe özgü model hatasıyla atlandı; koşu durdu."""


@dataclass(frozen=True)
class FallbackOutcome:
    """Bir kaydın sonucu; içerik taşımaz (sinyal hariç, `repr`'de görünmez)."""

    record: QuarantinedRecord
    status: Status
    # `unreadable`: neden (`empty`, `binary`, `no_text`); `skipped` ve `unstorable`: hata türü.
    detail: str | None = None
    # Yalnız `resolved` ve `already_resolved` iken dolu.
    signal: Signal | None = field(default=None, repr=False)
    # Seçilen adayın numarası ve istemdeki aday sayısı.
    candidate: int | None = None
    candidates: int = 0
    attempts: int = 0
    duration_seconds: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def run_fallback(
    conn: psycopg.Connection,
    llm: LLMSettings,
    *,
    limit: int | None = None,
    entities: EntityMap | None = None,
    complete_fn: Complete | None = None,
    page_size: int = PAGE_SIZE,
) -> Iterator[FallbackOutcome]:
    """Çözülmemiş karantinayı sırayla (en çok `limit` kayıt) işler; her sonuç kaydedildikten
    sonra verilir. Koşu sırasında karantinaya giren kayıtlar da sıraya girer."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    if page_size < 1:
        raise ValueError("page_size must be at least 1")
    entities = entities or EntityMap.load()
    after: QuarantinedRecord | None = None
    done = consecutive = 0
    while limit is None or done < limit:
        size = page_size if limit is None else min(page_size, limit - done)
        page = read_unresolved_quarantine(conn, limit=size, after=after, content_chars=SCAN_CHARS)
        if not page:
            return
        for record in page:
            after = record
            done += 1
            outcome = process_record(conn, record, llm, entities=entities, complete_fn=complete_fn)
            if outcome.status == "skipped":
                consecutive += 1
            elif outcome.attempts:
                consecutive = 0
            yield outcome
            if consecutive >= MAX_CONSECUTIVE_SKIPS:
                raise FallbackStoppedError(
                    f"{consecutive} records in a row were skipped after model request errors "
                    f"(last: {outcome.detail}); stopping"
                )


def process_record(
    conn: psycopg.Connection,
    record: QuarantinedRecord,
    llm: LLMSettings,
    *,
    entities: EntityMap,
    complete_fn: Complete | None = None,
) -> FallbackOutcome:
    """Tek kaydı işler ve sonucunu (yazıldıysa commit edilmiş) döndürür.

    Sunucu çapındaki model hatası (`LLMError`) ve diğer veritabanı hataları çağırana gider.
    """
    # Model çağrısından önce: açık işlem varsa model boşa çağrılmasın.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("process_record() needs an idle connection; commit or roll back first")
    prepared = prepare(record.content, length=record.content_length)
    if isinstance(prepared, Unreadable):
        return FallbackOutcome(record, "unreadable", prepared.reason)

    prompt = build_prompt(prepared)
    try:
        number, attempts, usage = _ask(llm, prompt, complete_fn or complete)
    except LLMError as exc:
        if not is_request_error(exc):
            raise
        label = type(exc).__name__
        if isinstance(exc, LLMHTTPError):
            label += f" {exc.status_code}"
        return FallbackOutcome(record, "skipped", label, candidates=prompt.count)

    called = {
        "candidates": prompt.count,
        "attempts": attempts,
        "duration_seconds": sum(u.duration_seconds for u in usage) if usage else None,
        "prompt_tokens": sum(u.prompt_tokens for u in usage) if usage else None,
        "completion_tokens": sum(u.completion_tokens for u in usage) if usage else None,
    }
    if number is None:
        return FallbackOutcome(record, "invalid_output", **called)

    signal = build_signal(record, prepared, number, llm.model, entities=entities)
    try:
        saved = save_llm_fallback_signal(conn, signal)
    except _UNSTORABLE as exc:
        # Hata metni içerik taşıyabilir; yalnız türü verilir.
        detail = type(exc).__name__
        return FallbackOutcome(record, "unstorable", detail, candidate=number, **called)
    status: Status = "resolved" if saved else "already_resolved"
    return FallbackOutcome(record, status, signal=signal, candidate=number, **called)


def build_signal(
    record: QuarantinedRecord,
    prepared: Prepared,
    number: int,
    model: str,
    *,
    entities: EntityMap,
) -> Signal:
    """Seçilen adayla sinyal; `number` 1'den başlar. Tür, zaman ve kaynak türü koddan."""
    if not 1 <= number <= len(prepared.candidates):
        raise ValueError("number must name one of the candidates")
    title = prepared.candidates[number - 1].text
    return Signal(
        raw_ref=record.raw_id,
        source_id=record.source_id,
        source_type=SOURCE_TYPE,
        received_at=record.received_at,
        occurred_at=None,
        entity=entities.find_in_text(title, prepared.body),
        kind=kinds.UNKNOWN,
        title=title,
        body=prepared.body,
        attributes={
            "quarantine_reason": record.reason,
            "quarantine_adapter": record.adapter,
            "title_candidate": number,
        },
        confidence=CONFIDENCE,
        provenance=Provenance(
            adapter=ADAPTER, adapter_version=ADAPTER_VERSION, method="llm_fallback", model=model
        ),
    )


def _ask(
    llm: LLMSettings, prompt: Prompt, complete_fn: Complete
) -> tuple[int | None, int, list[Completion]]:
    """(seçilen numara ya da `None`, deneme sayısı, tamamlanan çağrılar)."""
    usage: list[Completion] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        text = prompt.text if attempt == 1 else prompt.text + _RETRY_NOTE
        try:
            completion = complete_fn(
                llm,
                text,
                max_tokens=MAX_OUTPUT_TOKENS,
                response_format=response_schema(prompt.count),
            )
        except _BAD_ANSWER:
            continue
        usage.append(completion)
        number = parse_answer(completion.text, prompt.count)
        if number is not None:
            return number, attempt, usage
    return None, MAX_ATTEMPTS, usage
