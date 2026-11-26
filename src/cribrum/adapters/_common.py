"""Adaptörlerin ortak yardımcıları: JSON okuma, zaman ayrıştırma, kişisel veri maskeleme."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from cribrum.core.adapter import ParseError

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Telefon biçimleri: 0532 123 45 67, +90 532 123 45 67, (0532) 123 45 67, 5321234567.
# Rakamla bitişik uzun diziler (sipariş no) ve tarih-saat ("2026-11-26 12:00") eşleşmez.
_PHONE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s-]?)?\(?0?\d{3}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)"
)

EMAIL_MASK = "[email]"
PHONE_MASK = "[telefon]"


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
    """Serbest metindeki e-posta ve telefon numaralarını maskeler.

    Bilinen sınır: metin içindeki kişi adları güvenilir biçimde bulunamaz, maskelenmez.
    """
    return _PHONE.sub(PHONE_MASK, _EMAIL.sub(EMAIL_MASK, text))
