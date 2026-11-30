"""Olayın hangi prosedür paketine ait olduğunu belirler ve aday kartları bulur.

Paketleri tanımaz: paket nesneleri dışarıdan verilir.

Sıra:
1. Zorlanan paket (`forced`).
2. Kaynak etiketi (`source`): olayın sinyal kaynaklarını yalnız bir paket tanıyorsa o paket.
   Farklı paketlerin kaynakları birlikte geliyorsa belirsiz.
3. Kelime ve puan (`keywords`). Puan = paketin en iyi arama puanı / paketin eşiği
   (1 ve üstü "eşiği geçti").
   - Ayırt edici kelime yalnız bir pakette: o paket. Kendi puanı eşiğin altında kalıp başka
     bir paketinki geçiyorsa belirsiz.
   - İki pakette de kelime: eşiği geçenler arasında `SCORE_MARGIN` kat önde olan; yoksa
     belirsiz.
   - Hiç kelime yok: eşiği geçen tek paket ya da `SCORE_MARGIN` kat önde olan; yoksa
     belirsiz. Hiçbiri geçmiyorsa paket yok (`none`).
4. Belirsiz (`ambiguous`): insana yükseltilir.

Arama sinyal metninin tamamıyla yapılmaz: BM25 puanı sorgudaki her ortak kelimeyle büyür,
uzun metin mutlak eşiği tek başına aşar. Her sinyalde başlık ve gövdenin ilk
`BODY_SEARCH_CHARS` karakteri, cümle/satır parçaları halinde ayrı ayrı aranır; paketin puanı
parçaların en yükseğidir.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from cribrum.core.entities import fold
from cribrum.core.runbooks import MAX_MATCHES, Match, RunbookIndex, RunbookPack
from cribrum.store import IncidentSignal, PackMethod

# 2026-11-30 ölçümü (32 elle yazılmış sorgu, kaynak etiketi yok): 1.0 ve 1.2'de 31 doğru
# 1 yanlış; 1.5'te 31 doğru, 0 yanlış, 1 belirsiz.
SCORE_MARGIN = 1.5
BODY_SEARCH_CHARS = 500
SEGMENT_MAX_CHARS = 200

_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


@dataclass(frozen=True)
class Routing:
    method: PackMethod
    # Yalnız `source`, `keywords`, `forced` iken dolu.
    pack: str | None
    # {paket: en iyi puan / eşik}
    scores: Mapping[str, float]
    # Seçilen paketin eşiği geçen en iyi kartları (en çok 3); boş olabilir.
    candidates: tuple[Match, ...]


def segments(signal: IncidentSignal) -> list[str]:
    """Sinyalin aranacak parçaları."""
    parts = [signal.title, *_SENTENCE.split(signal.body[:BODY_SEARCH_CHARS])]
    out: list[str] = []
    for part in parts:
        words, length = [], 0
        for word in part.split():
            if words and length + len(word) > SEGMENT_MAX_CHARS:
                out.append(" ".join(words))
                words, length = [], 0
            words.append(word[:SEGMENT_MAX_CHARS])
            length += len(words[-1]) + 1
        if words:
            out.append(" ".join(words))
    return out


class PackRouter:
    def __init__(self, packs: Mapping[str, RunbookPack]) -> None:
        if not packs:
            raise ValueError("at least one pack is required")
        self.packs = dict(packs)
        self._indexes = {name: RunbookIndex(pack) for name, pack in packs.items()}
        self._owner: dict[str, str] = {}
        for name, pack in packs.items():
            for source_id in pack.source_ids:
                other = self._owner.setdefault(source_id, name)
                if other != name:
                    raise ValueError(
                        f"source id {source_id!r} is claimed by both {other!r} and {name!r}"
                    )
        self._keywords = {name: _keyword_pattern(pack.keywords) for name, pack in packs.items()}

    def route(
        self,
        signals: Sequence[IncidentSignal],
        *,
        forced: str | None = None,
        use_source_labels: bool = True,
    ) -> Routing:
        if forced is not None and forced not in self.packs:
            raise ValueError(f"unknown pack: {forced!r}")
        texts = list(dict.fromkeys(part for signal in signals for part in segments(signal)))
        found = {name: self._search(name, texts) for name in self.packs}
        scores = {name: round(best, 4) for name, (best, _) in found.items()}

        if forced is not None:
            method, pack = "forced", forced
        else:
            owners = set()
            if use_source_labels:
                owners = {self._owner[s.source_id] for s in signals if s.source_id in self._owner}
            if len(owners) == 1:
                method, pack = "source", owners.pop()
            elif owners:
                method, pack = "ambiguous", None
            else:
                method, pack = self._by_content(texts, {n: best for n, (best, _) in found.items()})

        return Routing(method, pack, scores, found[pack][1] if pack is not None else ())

    def _search(self, name: str, texts: Sequence[str]) -> tuple[float, tuple[Match, ...]]:
        index = self._indexes[name]
        best = 0.0
        matches: dict[str, Match] = {}
        for text in texts:
            result = index.search(text)
            best = max(best, result.best_score)
            for match in result.matches:
                known = matches.get(match.runbook.id)
                if known is None or match.score > known.score:
                    matches[match.runbook.id] = match
        ranked = sorted(matches.values(), key=lambda m: (-m.score, m.runbook.id))
        return best / index.pack.min_score, tuple(ranked[:MAX_MATCHES])

    def _by_content(
        self, texts: Sequence[str], ratios: Mapping[str, float]
    ) -> tuple[PackMethod, str | None]:
        folded = [fold(text) for text in texts]
        keyed = [
            name
            for name, pattern in self._keywords.items()
            if pattern is not None and any(pattern.search(text) for text in folded)
        ]
        passing = [name for name, ratio in ratios.items() if ratio >= 1]

        if len(keyed) == 1:
            if passing and keyed[0] not in passing:
                return "ambiguous", None
            return "keywords", keyed[0]
        if keyed:
            contenders = [name for name in keyed if name in passing]
            if not contenders:
                return "ambiguous", None
        else:
            contenders = passing
            if not contenders:
                return "none", None

        first, *rest = sorted(contenders, key=lambda name: -ratios[name])
        if not rest or ratios[first] >= SCORE_MARGIN * ratios[rest[0]]:
            return "keywords", first
        return "ambiguous", None


def _keyword_pattern(keywords: Sequence[str]) -> re.Pattern[str] | None:
    """Katlanmış metinde (kelimeler tek boşlukla ayrık) kelime sınırında arayan desen."""
    if not keywords:
        return None
    alternatives = [
        re.escape(fold(keyword.removesuffix("*"))) + ("" if keyword.endswith("*") else r"(?![^ ])")
        for keyword in keywords
    ]
    return re.compile(rf"(?<![^ ])(?:{'|'.join(alternatives)})")
