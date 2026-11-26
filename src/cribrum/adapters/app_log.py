"""Uygulama logu adaptörü (JSONL; bir satır = bir ham kayıt).

Beklenen alanlar: `ts` (saat dilimli ISO 8601), `level`, `service`, `message`;
isteğe bağlı: `event`, `request_id`, `status_code`. Saat dilimi olmayan satır reddedilir.
"""

from __future__ import annotations

from cribrum.adapters._common import (
    optional_str,
    parse_timestamp,
    require_str,
    try_json_object,
)
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import EntityMap
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "app_log"

_REQUIRED_KEYS = {"ts", "level", "service", "message"}
_LEVEL_KIND = {
    "debug": kinds.INFO,
    "info": kinds.INFO,
    "warn": kinds.WARNING,
    "warning": kinds.WARNING,
    "error": kinds.ERROR,
    "critical": kinds.ERROR,
    "fatal": kinds.ERROR,
}


class AppLogAdapter(Adapter):
    name = "app_log"
    version = "1.0"

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        # Tek satırlık JSON nesnesi; çok satırlı içerik bir log satırı değildir.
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
            raise ParseError(f"unknown log level: {level!r}")
        service = require_str(obj, "service")
        message = require_str(obj, "message")
        event = optional_str(obj, "event")

        status_code = obj.get("status_code")
        if status_code is not None and not isinstance(status_code, int):
            raise ParseError("field status_code must be an integer")

        first_line = message.strip().splitlines()[0]
        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=f"{service}: {first_line}",
            body=message,
            occurred_at=occurred_at,
            entity=self.entities.resolve(service),
            kind=_LEVEL_KIND[level],
            attributes={
                "level": level,
                "service": service,
                "event": event,
                "request_id": optional_str(obj, "request_id"),
                "status_code": status_code,
            },
            dedup_key=f"{raw.source_id}:{service}:{event}" if event else None,
        )
