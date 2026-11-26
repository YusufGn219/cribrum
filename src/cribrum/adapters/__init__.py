"""Kaynak adaptörleri: ham kaydı tanır (`detect`) ve ortak şemaya çevirir (`parse`)."""

from __future__ import annotations

from cribrum.adapters.app_log import AppLogAdapter
from cribrum.adapters.issue_tracker import IssueTrackerAdapter
from cribrum.adapters.status_page import StatusPageAdapter
from cribrum.adapters.support_form import SupportFormAdapter
from cribrum.core.adapter import Adapter
from cribrum.core.entities import EntityMap

__all__ = [
    "AppLogAdapter",
    "IssueTrackerAdapter",
    "StatusPageAdapter",
    "SupportFormAdapter",
    "default_adapters",
]


def default_adapters(entities: EntityMap | None = None) -> list[Adapter]:
    """Varsayılan adaptörler, denenme sırasıyla. Biçimler örtüşmez; sıra yine de sabittir."""
    entities = entities or EntityMap.load()
    return [
        StatusPageAdapter(entities),
        AppLogAdapter(entities),
        SupportFormAdapter(entities),
        IssueTrackerAdapter(entities),
    ]
