"""Kaynak adaptörleri: ham kaydı tanır (`detect`) ve ortak şemaya çevirir (`parse`)."""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Sequence
from importlib.resources import files

from cribrum.adapters.app_log import AppLogAdapter
from cribrum.adapters.depot_report import DepotReportAdapter
from cribrum.adapters.fleet_support_form import FleetSupportFormAdapter
from cribrum.adapters.issue_tracker import IssueTrackerAdapter
from cribrum.adapters.status_page import StatusPageAdapter
from cribrum.adapters.support_form import SupportFormAdapter
from cribrum.adapters.vehicle_telemetry import VehicleTelemetryAdapter
from cribrum.core.adapter import Adapter
from cribrum.core.entities import EntityMap

__all__ = [
    "AppLogAdapter",
    "DepotReportAdapter",
    "FleetSupportFormAdapter",
    "IssueTrackerAdapter",
    "StatusPageAdapter",
    "SupportFormAdapter",
    "VehicleTelemetryAdapter",
    "default_adapters",
    "fleet_entities",
    "urgent_note_resolver",
]


def fleet_entities() -> EntityMap:
    """Araç filosu paketinin takma adları (`resources/fleet_entities.toml`)."""
    data = files("cribrum.resources").joinpath("fleet_entities.toml").read_bytes()
    raw = tomllib.loads(data.decode("utf-8"))
    for entity, names in raw.items():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError(f"Aliases of {entity!r} must be a list of strings")
    return EntityMap.from_mapping(raw)


def default_adapters(
    entities: EntityMap | None = None, fleet: EntityMap | None = None
) -> list[Adapter]:
    """Varsayılan adaptörler, denenme sırasıyla. Biçimler örtüşmez; sıra yine de sabittir.

    Filo adaptörleri kendi takma ad dosyasını kullanır (`fleet`); ortak liste onlara verilmez."""
    entities = entities or EntityMap.load()
    fleet = fleet or fleet_entities()
    return [
        StatusPageAdapter(entities),
        VehicleTelemetryAdapter(fleet),
        AppLogAdapter(entities),
        DepotReportAdapter(fleet),
        # Aynı biçim, kaynak etiketiyle ayrılır: filoya bağlı örnek ortak olandan önce denenir.
        FleetSupportFormAdapter(fleet),
        SupportFormAdapter(entities),
        IssueTrackerAdapter(entities),
    ]


def urgent_note_resolver(adapters: Sequence[Adapter]) -> Callable[[str, str], str]:
    """(kaynak etiketi, kaynak türü) -> o kaynağa özgü acil ipucu; yoksa boş metin.

    İpucu adaptörün `urgent_note` alanından gelir. Adaptör `source_ids` taşıyorsa ipucu yalnız o
    kaynaklara uygulanır (ortak biçimin filoya bağlı örneği); taşımıyorsa kaynak türündeki her
    kayda uygulanır. Kaynak etiketi eşleşmesi türe göre önceliklidir. Çekirdek ve triyaj
    adaptörleri tanımaz; yalnız bu işlevin döndürdüğü çözücüyü kullanır."""
    by_source: dict[str, str] = {}
    by_type: dict[str, str] = {}
    for adapter in adapters:
        note = getattr(adapter, "urgent_note", "")
        if not note:
            continue
        source_ids = getattr(adapter, "source_ids", None)
        if source_ids:
            for source_id in source_ids:
                by_source.setdefault(source_id, note)
        else:
            by_type.setdefault(adapter.source_type, note)  # type: ignore[attr-defined]

    def resolve(source_id: str, source_type: str) -> str:
        return by_source.get(source_id) or by_type.get(source_type, "")

    return resolve
