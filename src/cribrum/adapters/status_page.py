"""Durum sayfası adaptörü (Atlassian Statuspage v2 olay nesnesi).

Bir ham kayıt = bir olay nesnesi (`incidents.json` içindeki tek bir öğe).
Olay güncellenince içerik değişir ve yeni bir ham kayıt olur; `dedup_key` (olay no)
gruplamada onu aynı olaya bağlar.
"""

from __future__ import annotations

from typing import Any

from cribrum.adapters._common import (
    optional_str,
    parse_timestamp,
    require_str,
    try_json_object,
)
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import UNKNOWN, EntityMap
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "status_page"

_REQUIRED_KEYS = {"id", "name", "status", "impact", "incident_updates"}
_MAINTENANCE_STATUSES = {"scheduled", "in_progress", "verifying", "completed"}
_IMPACT_KIND = {
    "critical": kinds.OUTAGE,
    "major": kinds.OUTAGE,
    "minor": kinds.DEGRADATION,
    "none": kinds.INFO,
    "maintenance": kinds.MAINTENANCE,
}


class StatusPageAdapter(Adapter):
    name = "status_page"
    version = "1.0"

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        obj = try_json_object(raw.content)
        return obj is not None and obj.keys() >= _REQUIRED_KEYS

    def parse(self, raw: RawRecord) -> Signal:
        obj = try_json_object(raw.content)
        if obj is None:
            raise ParseError("content is not a JSON object")

        incident_id = require_str(obj, "id")
        title = require_str(obj, "name")
        status = require_str(obj, "status").lower()
        impact = require_str(obj, "impact").lower()
        created_at = parse_timestamp(obj.get("created_at"), "created_at")
        started_raw = obj.get("started_at")
        occurred_at = parse_timestamp(started_raw, "started_at") if started_raw else created_at
        updated_raw = obj.get("updated_at")
        updated_at = parse_timestamp(updated_raw, "updated_at") if updated_raw else None

        components = _component_names(obj.get("components"))
        entity = self.entities.resolve_many(components)
        if entity == UNKNOWN:
            entity = self.entities.find_in_text(title)

        if status in _MAINTENANCE_STATUSES:
            kind = kinds.MAINTENANCE
        else:
            kind = _IMPACT_KIND.get(impact, kinds.UNKNOWN)

        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=title,
            body=_latest_update_body(obj.get("incident_updates")),
            occurred_at=occurred_at,
            entity=entity,
            kind=kind,
            attributes={
                "status": status,
                "impact": impact,
                "updated_at": updated_at.isoformat() if updated_at else None,
                "components": ", ".join(components) or None,
                "shortlink": optional_str(obj, "shortlink"),
            },
            dedup_key=f"{raw.source_id}:{incident_id}",
        )


def _component_names(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ParseError("field components must be a list")
    names = []
    for item in value:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return names


def _latest_update_body(value: Any) -> str:
    """En son güncellemenin metni; güncelleme yoksa boş."""
    if not isinstance(value, list):
        raise ParseError("field incident_updates must be a list")
    updates = []
    for item in value:
        if not isinstance(item, dict):
            raise ParseError("incident_updates items must be objects")
        when = parse_timestamp(item.get("created_at"), "incident_updates.created_at")
        body = item.get("body")
        updates.append((when, body if isinstance(body, str) else ""))
    if not updates:
        return ""
    return max(updates, key=lambda pair: pair[0])[1]
