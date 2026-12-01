"""Kaynak adaptörleri: ham kaydı tanır (`detect`) ve ortak şemaya çevirir (`parse`)."""

from __future__ import annotations

import tomllib
from importlib.resources import files

from cribrum.adapters.app_log import AppLogAdapter
from cribrum.adapters.depot_report import DepotReportAdapter
from cribrum.adapters.issue_tracker import IssueTrackerAdapter
from cribrum.adapters.status_page import StatusPageAdapter
from cribrum.adapters.support_form import SupportFormAdapter
from cribrum.adapters.vehicle_telemetry import VehicleTelemetryAdapter
from cribrum.core.adapter import Adapter
from cribrum.core.entities import EntityMap

__all__ = [
    "AppLogAdapter",
    "DepotReportAdapter",
    "IssueTrackerAdapter",
    "StatusPageAdapter",
    "SupportFormAdapter",
    "VehicleTelemetryAdapter",
    "default_adapters",
    "fleet_entities",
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
        SupportFormAdapter(entities),
        IssueTrackerAdapter(entities),
    ]
