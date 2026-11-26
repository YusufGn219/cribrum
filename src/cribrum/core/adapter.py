"""Adaptör arayüzü ve normalizasyon.

Her adaptör iki iş yapar:
- `detect(raw)`: "bu kayıt benim biçimim mi?"
- `parse(raw)`: kaydı `Signal`'e çevirir; çeviremezse `ParseError` verir.

`normalize()` asla çökmez: sonuç ya geçerli bir sinyal (`Normalized`) ya da nedeni
yazılı bir ret (`Rejected`) olur. Ret karantinaya gider; hiçbir kayıt sessizce kaybolmaz.
"Parse sonucu her zaman şemaya uygundur" kuralı burada, tek yerde güvenceye alınır.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal

from pydantic import ValidationError

from cribrum.core.schema import AttributeValue, Provenance, RawRecord, Signal

RejectReason = Literal["no_adapter", "parse_error", "adapter_error", "invalid_output"]

# Karantina kaydındaki açıklama bu uzunlukta kesilir.
DETAIL_MAX_CHARS = 500


class ParseError(Exception):
    """Adaptör kaydı tanıdı ama çeviremedi (eksik alan, bozuk JSON vb.)."""


class Adapter(ABC):
    """Tüm kaynak adaptörlerinin temeli."""

    name: ClassVar[str]
    # Ayrıştırma kuralı değişince artırılır; sinyalin `provenance`'ına yazılır.
    version: ClassVar[str]

    @abstractmethod
    def detect(self, raw: RawRecord) -> bool: ...

    @abstractmethod
    def parse(self, raw: RawRecord) -> Signal: ...

    def provenance(self) -> Provenance:
        return Provenance(adapter=self.name, adapter_version=self.version, method="deterministic")

    def build_signal(
        self,
        raw: RawRecord,
        *,
        source_type: str,
        title: str,
        body: str = "",
        occurred_at: datetime | None = None,
        entity: str = "unknown",
        kind: str = "unknown",
        attributes: dict[str, AttributeValue] | None = None,
        dedup_key: str | None = None,
        confidence: float = 1.0,
    ) -> Signal:
        """Sinyali ham kayda bağlı kurar; kimlik, kaynak ve geliş zamanı ham kayıttan gelir."""
        return Signal(
            raw_ref=raw.raw_id,
            source_id=raw.source_id,
            source_type=source_type,
            received_at=raw.received_at,
            occurred_at=occurred_at,
            entity=entity,
            kind=kind,
            title=title,
            body=body,
            attributes=attributes or {},
            dedup_key=dedup_key,
            confidence=confidence,
            provenance=self.provenance(),
        )


@dataclass(frozen=True)
class Normalized:
    signal: Signal
    adapter: str


@dataclass(frozen=True)
class Rejected:
    raw_id: str
    reason: RejectReason
    detail: str
    adapter: str | None = None


def _clip(text: str) -> str:
    return text if len(text) <= DETAIL_MAX_CHARS else text[:DETAIL_MAX_CHARS]


def normalize(raw: RawRecord, adapters: Sequence[Adapter]) -> Normalized | Rejected:
    """Kaydı tanıyan ilk adaptörle çevirir. Sıra önemlidir: ilk eşleşen kazanır."""
    for adapter in adapters:
        try:
            matched = adapter.detect(raw)
        except Exception as exc:
            # Adaptör hatası gizlenmez; kayıt karantinaya gider, hata görünür olur.
            return Rejected(raw.raw_id, "adapter_error", _clip(f"detect: {exc!r}"), adapter.name)
        if not matched:
            continue

        try:
            produced = adapter.parse(raw)
        except ParseError as exc:
            return Rejected(raw.raw_id, "parse_error", _clip(str(exc)), adapter.name)
        except ValidationError as exc:
            return Rejected(raw.raw_id, "invalid_output", _clip(str(exc)), adapter.name)
        except Exception as exc:
            return Rejected(raw.raw_id, "adapter_error", _clip(f"parse: {exc!r}"), adapter.name)

        return _verify(raw, adapter, produced)

    return Rejected(raw.raw_id, "no_adapter", "no adapter recognized the record")


def _verify(raw: RawRecord, adapter: Adapter, produced: object) -> Normalized | Rejected:
    """Adaptör çıktısını şemaya karşı yeniden doğrular ve ham kayda bağlı olduğunu denetler."""
    if not isinstance(produced, Signal):
        detail = f"expected Signal, got {type(produced).__name__}"
        return Rejected(raw.raw_id, "invalid_output", detail, adapter.name)

    # `model_construct` ile doğrulama atlanmış olabilir; yeniden doğrulanır.
    try:
        signal = Signal.model_validate(produced.model_dump())
    except ValidationError as exc:
        return Rejected(raw.raw_id, "invalid_output", _clip(str(exc)), adapter.name)
    except Exception as exc:
        # Eksik alanlı bir nesne dökülürken bile hata verebilir.
        return Rejected(raw.raw_id, "invalid_output", _clip(repr(exc)), adapter.name)

    if signal.raw_ref != raw.raw_id or signal.source_id != raw.source_id:
        detail = "signal is not bound to this raw record"
        return Rejected(raw.raw_id, "invalid_output", detail, adapter.name)

    return Normalized(signal=signal, adapter=adapter.name)
