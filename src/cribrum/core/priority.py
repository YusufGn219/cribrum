"""Olay önceliği: tür tablosu ve ifade tabanıyla koddan hesaplanır.

Sıra: bilgi < izle < mudahale < acil. Olayın önceliği sinyallerinin en yükseğidir.

Tür tablosu:
- outage: acil (her varlık)
- degradation, error: mudahale; varlık payment/database ise acil
- complaint: izle (olayda 3 ve üzeri şikâyet varsa mudahale); payment/database ise mudahale
- warning: izle
- maintenance, info: bilgi

İfade tabanı (`resources/priority.toml`) yalnız yükseltir; kaynağın maintenance ya da info
dediği sinyale uygulanmaz.

Türü bilinmeyen sinyal (`unknown` ya da tabloda olmayan ad):
- payment/database varlığında en az mudahale,
- model türleri kullanılıyorsa (`model_kinds`, sinyal başına):
  - model o sinyale bir tür söylediyse tablo o türle uygulanır; sonuç en az izle olur ve
    ifade ve varlık tabanının altına inemez (`model_kind`),
  - söylemediyse (sinyal isteme giremedi) en az izle (`unprompted`): sessizce yok sayılmaz.
Türü bilinen sinyalde model türü hiçbir şeyi değiştirmez.

Modelin acil yargısı (`model_urgent`): model bir sinyalin beklemeyecek bir durum anlattığını
söylerse o sinyal acil sayılır (`model_urgent`). Yalnız yükseltir; "değil" demesi hiçbir kuralı
düşürmez. Hangi sinyallerin sorulacağına çağıran karar verir (yalnız kullanıcı yazısı).

Sonuç, olay önceliğine ulaşan sinyallerin sırasını da verir (`Assessment.top`) ve
bunlardan hangilerinin o düzeye model yargısı olmadan, kod kurallarıyla ulaştığını
(`Assessment.top_by_code`): acil önceliğin kanıt denetimi (`core.evidence`) bunlara bakar.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Literal, Protocol, get_args

from cribrum.core import kinds
from cribrum.core.entities import fold

Priority = Literal["bilgi", "izle", "mudahale", "acil"]
# Önceliğin nereden geldiği. `entity`: türü bilinmeyen sinyalin varlık tabanı.
# `unprompted`: türü bilinmeyen, isteme giremediği için modelden türü alınamamış sinyal.
PrioritySource = Literal["kind", "phrase", "entity", "model_urgent", "model_kind", "unprompted"]

# Küçükten büyüğe.
PRIORITIES: tuple[Priority, ...] = get_args(Priority)
CRITICAL_ENTITIES = frozenset({"payment", "database"})
COMPLAINT_ESCALATION_COUNT = 3
# Türü modelden gelen sonucun inebileceği en düşük düzey: model tek başına olayı "bilgi" yapamaz.
MODEL_KIND_FLOOR: Priority = "izle"
# Modelin görmediği türü bilinmeyen sinyalin en düşük düzeyi.
UNPROMPTED_FLOOR: Priority = "izle"
# Tabloda karşılığı olan türler; model de yalnız bunlardan birini söyleyebilir.
KNOWN_KINDS = tuple(kind for kind in kinds.ALL if kind != kinds.UNKNOWN)
_NO_PHRASE_KINDS = frozenset({kinds.MAINTENANCE, kinds.INFO})
# Aynı düzeyi birden çok kural veriyorsa hangisi yazılır (büyük önce): kod, modelden önce.
_SOURCE_RANK: dict[str, int] = {
    "kind": 5,
    "phrase": 4,
    "entity": 3,
    "model_urgent": 2,
    "model_kind": 1,
    "unprompted": 0,
}
# Düzeye modelin yargısıyla ulaşılan kaynaklar: kod kuralı sayılmaz.
_FROM_MODEL = frozenset({"model_urgent", "model_kind"})


class SignalFacts(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def entity(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def body(self) -> str: ...


@dataclass(frozen=True)
class Assessment:
    priority: Priority
    source: PrioritySource
    # Kendi düzeyi olay önceliğine eşit olan sinyallerin girdi listesindeki sırası.
    top: tuple[int, ...] = ()
    # `top` içinden, düzeye kaynağın söylediği tür ya da ifade tabanıyla ulaşanlar.
    top_by_code: tuple[int, ...] = ()


def kind_priority(kind: str, entity: str, complaints: int) -> Priority:
    """Tür tablosu. `complaints`: olaydaki şikâyet sayısı. Bilinmeyen tür hatadır."""
    critical = entity in CRITICAL_ENTITIES
    if kind == kinds.OUTAGE:
        return "acil"
    if kind in (kinds.DEGRADATION, kinds.ERROR):
        return "acil" if critical else "mudahale"
    if kind == kinds.COMPLAINT:
        return "mudahale" if critical or complaints >= COMPLAINT_ESCALATION_COUNT else "izle"
    if kind == kinds.WARNING:
        return "izle"
    if kind in (kinds.MAINTENANCE, kinds.INFO):
        return "bilgi"
    raise ValueError(f"no priority rule for kind {kind!r}")


class PriorityRules:
    """Tür tablosu ve ifade listesi."""

    def __init__(self, phrases: Mapping[str, Sequence[str]]) -> None:
        unknown = set(phrases) - set(PRIORITIES)
        if unknown:
            raise ValueError(f"unknown priority level(s): {', '.join(sorted(unknown))}")
        # Yüksek düzey önce: ilk eşleşen yeter.
        self._patterns = [
            (level, _pattern(phrases[level])) for level in reversed(PRIORITIES) if level in phrases
        ]

    @classmethod
    def load(cls, path: Path | None = None) -> PriorityRules:
        """İfade dosyasını okur; yol verilmezse paketteki varsayılan dosya kullanılır."""
        if path is None:
            data = files("cribrum.resources").joinpath("priority.toml").read_bytes()
        else:
            data = Path(path).read_bytes()
        return cls(tomllib.loads(data.decode("utf-8")))

    def phrase_priority(self, *texts: str) -> Priority | None:
        """Metinlerde geçen ifadelerin en yüksek düzeyi; ifade yoksa `None`."""
        folded = [fold(text) for text in texts]
        for level, pattern in self._patterns:
            if any(pattern.search(text) for text in folded):
                return level
        return None

    def assess(
        self,
        signals: Sequence[SignalFacts],
        *,
        model_kinds: Sequence[str | None] | None = None,
        model_urgent: Sequence[bool] | None = None,
    ) -> Assessment | None:
        """Olayın önceliği; hiçbir kural bir şey söylemiyorsa `None`.

        `model_kinds`: `signals` ile aynı sırada, modelin her sinyal için söylediği tür
        (`None`: söylemedi). Verilmezse model türleri kullanılmaz (model çağrılmadı ya da
        yanıtı reddedildi) ve türü bilinmeyen sinyale taban uygulanmaz.
        `model_urgent`: aynı sırada, modelin o sinyale acil deyip demediği.
        """
        if model_urgent is not None and len(model_urgent) != len(signals):
            raise ValueError("model_urgent must have one entry per signal")
        if model_kinds is not None:
            if len(model_kinds) != len(signals):
                raise ValueError("model_kinds must have one entry per signal")
            for kind in model_kinds:
                if kind is not None and kind not in KNOWN_KINDS:
                    raise ValueError(f"invalid model kind: {kind!r}")
        given = [
            None if model_kinds is None or s.kind in KNOWN_KINDS else model_kinds[i]
            for i, s in enumerate(signals)
        ]
        # Model "şikâyet" dediği türü bilinmeyen sinyaller de şikâyet sayısına girer.
        complaints = sum(s.kind == kinds.COMPLAINT for s in signals) + given.count(kinds.COMPLAINT)
        levels: list[Assessment | None] = []
        urgent = [False] * len(signals) if model_urgent is None else model_urgent
        for signal, model_kind, is_urgent in zip(signals, given, urgent, strict=True):
            found: list[Assessment] = []
            if is_urgent:
                found.append(Assessment("acil", "model_urgent"))
            if signal.kind in KNOWN_KINDS:
                level = kind_priority(signal.kind, signal.entity, complaints)
                found.append(Assessment(level, "kind"))
            else:
                if signal.entity in CRITICAL_ENTITIES:
                    found.append(Assessment("mudahale", "entity"))
                if model_kind is not None:
                    level = kind_priority(model_kind, signal.entity, complaints)
                    level = max(level, MODEL_KIND_FLOOR, key=PRIORITIES.index)
                    found.append(Assessment(level, "model_kind"))
                elif model_kinds is not None:
                    found.append(Assessment(UNPROMPTED_FLOOR, "unprompted"))
            if signal.kind not in _NO_PHRASE_KINDS:
                level = self.phrase_priority(signal.title, signal.body)
                if level is not None:
                    found.append(Assessment(level, "phrase"))
            levels.append(max(found, key=_rank) if found else None)
        best = max((a for a in levels if a is not None), key=_rank, default=None)
        if best is None:
            return None
        top = tuple(
            i for i, a in enumerate(levels) if a is not None and a.priority == best.priority
        )
        # Eşit düzeyde kod kuralı modelden önce yazılır: model kaynağı kaldıysa kod ulaşmadı.
        top_by_code = tuple(i for i in top if levels[i].source not in _FROM_MODEL)
        return Assessment(best.priority, best.source, top, top_by_code)


def _rank(assessment: Assessment) -> tuple[int, int]:
    return PRIORITIES.index(assessment.priority), _SOURCE_RANK[assessment.source]


def _pattern(phrases: Sequence[str]) -> re.Pattern[str]:
    """Katlanmış metinde kelime sınırında arayan desen; sonu `*` olan ifade ek alabilir."""
    if not isinstance(phrases, list | tuple) or not phrases:
        raise ValueError("each priority level needs a non-empty phrase list")
    alternatives = []
    for phrase in phrases:
        stem = phrase.removesuffix("*") if isinstance(phrase, str) else ""
        if "*" in stem or not fold(stem):
            raise ValueError(f"invalid phrase {phrase!r}: '*' is allowed only at the end")
        alternatives.append(re.escape(fold(stem)) + ("" if phrase.endswith("*") else r"(?![^ ])"))
    return re.compile(rf"(?<![^ ])(?:{'|'.join(alternatives)})")
