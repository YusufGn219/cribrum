"""Adaptörlerin ortak yardımcıları: JSON okuma, zaman ayrıştırma, kişisel veri maskeleme."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from cribrum.core.adapter import ParseError
from cribrum.core.privacy import mask_identifiers, strip_invisible


def try_json_object(content: str) -> dict[str, Any] | None:
    """`detect` için: içerik tek bir JSON nesnesiyse onu döndürür, değilse None (hata vermez)."""
    text = content.strip()
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def require_str(obj: Mapping[str, Any], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ParseError(f"missing or empty field: {key}")
    return value


def optional_str(obj: Mapping[str, Any], key: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ParseError(f"field {key} must be a string")
    return value.strip() or None


def parse_timestamp(value: Any, field: str) -> datetime:
    """ISO 8601 zamanı okur. Saat dilimi yoksa reddeder: saat tahmin edilmez."""
    if not isinstance(value, str) or not value.strip():
        raise ParseError(f"missing or empty timestamp: {field}")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ParseError(f"invalid timestamp in {field}: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ParseError(f"timestamp without timezone in {field}: {value!r}")
    return parsed


def mask_personal_data(text: str) -> str:
    """Düz metindeki e-posta, telefon, TC kimlik no ve vergi no'yu maskeler.

    Önce görünmez karakterler atılır (`strip_invisible`): araya yumuşak tire ya da sıfır
    genişlikli boşluk konmuş numara da maskelenir. Kurallar `cribrum.core.privacy` içinde.
    Bilinen sınır: kişi adları bulunamaz.
    """
    return mask_identifiers(strip_invisible(text))
