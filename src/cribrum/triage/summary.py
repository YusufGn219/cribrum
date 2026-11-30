"""Olay özeti: sinyal başlıklarından aynen (çıkarımsal); model kullanılmaz."""

from __future__ import annotations

from collections.abc import Sequence

from cribrum.core.entities import fold
from cribrum.core.priority import PRIORITIES, PriorityRules
from cribrum.core.privacy import mask_markdown
from cribrum.store import IncidentSignal
from cribrum.triage.prompt import clean

SUMMARY_CHARS = 300
NO_TITLE = "(okunabilir başlık yok)"
_SEPARATOR = " | "


def build_summary(signals: Sequence[IncidentSignal], rules: PriorityRules) -> str:
    """Başlıklar, kod önceliği yüksek olan önce; yinelenen bir kez, maskeli ve temizlenmiş.

    En çok `SUMMARY_CHARS` karakter. Sığmayan başlık sayısı sona `(+N)` olarak yazılır.
    Temizlenince hiçbir başlık kalmazsa `NO_TITLE` (önerinin özeti boş olamaz).
    """

    def order(signal: IncidentSignal) -> tuple:
        assessed = rules.assess([signal])
        rank = -1 if assessed is None else PRIORITIES.index(assessed.priority)
        return (-rank, signal.time, signal.id)

    titles: dict[str, str] = {}
    for signal in sorted(signals, key=order):
        # Maske kırpmadan önce: yarım kalmış numara maskeden kaçmasın.
        title = mask_markdown(clean(signal.title))
        if title:
            titles.setdefault(fold(title) or title, title)
    if not titles:
        return NO_TITLE

    ordered = list(titles.values())
    for count in range(len(ordered), 0, -1):
        rest = len(ordered) - count
        text = _SEPARATOR.join(ordered[:count]) + (f" (+{rest})" if rest else "")
        if len(text) <= SUMMARY_CHARS:
            return text
    suffix = f" (+{len(ordered) - 1})" if len(ordered) > 1 else ""
    return ordered[0][: SUMMARY_CHARS - len(suffix) - 1] + "…" + suffix
