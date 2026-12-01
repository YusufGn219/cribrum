"""Araç telemetri adaptörü (otonom araç filosu paketi; JSONL, bir satır = bir ham kayıt).

Beklenen alanlar: `ts` (saat dilimli ISO 8601), `vehicle_id`, `subsystem`, `event`, `message`,
`level` (`INFO`, `WARN`, `ERROR`, `CRITICAL`). İsteğe bağlı: `speed_kmh`, `battery_pct`
(sayı), `zone`. Uygulama logundan farkı: `service` yok, `vehicle_id` ve `subsystem` var; iki
biçim birbirini tanımaz. Saat dilimi olmayan satır reddedilir.

`CRITICAL` kesinti (`outage`) sayılır: araç ana işlevini yapamıyor.
"""

from __future__ import annotations

from typing import Any

from cribrum.adapters._common import (
    mask_personal_data,
    optional_str,
    parse_timestamp,
    require_str,
    try_json_object,
)
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import UNKNOWN, EntityMap
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "vehicle_telemetry"

_REQUIRED_KEYS = {"ts", "vehicle_id", "subsystem", "event", "message", "level"}
_LEVEL_KIND = {
    "info": kinds.INFO,
    "warn": kinds.WARNING,
    "error": kinds.ERROR,
    "critical": kinds.OUTAGE,
}
_TITLE_CHARS = 200


class VehicleTelemetryAdapter(Adapter):
    name = "vehicle_telemetry"
    version = "1.0"

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        # Tek satırlık JSON nesnesi; çok satırlı içerik bir telemetri satırı değildir.
        if "\n" in raw.content.strip():
            return False
        obj = try_json_object(raw.content)
        return obj is not None and obj.keys() >= _REQUIRED_KEYS

    def parse(self, raw: RawRecord) -> Signal:
        obj = try_json_object(raw.content)
        if obj is None:
            raise ParseError("content is not a JSON object")

        occurred_at = parse_timestamp(obj.get("ts"), "ts")
        level = require_str(obj, "level").lower()
        if level not in _LEVEL_KIND:
            raise ParseError(f"unknown telemetry level: {level!r}")
        vehicle_id = require_str(obj, "vehicle_id")
        subsystem = require_str(obj, "subsystem")
        event = require_str(obj, "event")
        message = mask_personal_data(require_str(obj, "message"))

        entity = self.entities.resolve(subsystem)
        if entity == UNKNOWN:
            entity = self.entities.find_in_text(message)

        first_line = message.strip().splitlines()[0][:_TITLE_CHARS]
        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=f"{vehicle_id} {subsystem}: {first_line}",
            body=message,
            occurred_at=occurred_at,
            entity=entity,
            kind=_LEVEL_KIND[level],
            attributes={
                "level": level,
                "vehicle_id": vehicle_id,
                "subsystem": subsystem,
                "event": event,
                "speed_kmh": _number(obj, "speed_kmh"),
                "battery_pct": _number(obj, "battery_pct"),
                "zone": optional_str(obj, "zone"),
            },
            dedup_key=f"{raw.source_id}:{vehicle_id}:{event}",
        )


def _number(obj: dict[str, Any], key: str) -> float | None:
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ParseError(f"field {key} must be a number")
    return float(value)
