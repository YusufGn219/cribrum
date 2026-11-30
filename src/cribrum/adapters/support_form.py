"""Destek formu adaptörü (CSV).

Bir ham kayıt = CSV başlık satırı + tek veri satırı; konum `dosya:satır_no` olarak
ham kayıtta tutulur. Böylece ham kayıt kendi başına okunabilir ve değiştirilmez.

Kişisel veri: yalnız izinli sütunlar sinyale taşınır (müşteri adı, e-posta, telefon
sütunları taşınmaz). Konu ve mesajdaki e-posta ve telefon numaraları maskelenir.
"""

from __future__ import annotations

import csv
import io

from cribrum.adapters._common import mask_personal_data, parse_timestamp
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import UNKNOWN, EntityMap
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "support_form"

_REQUIRED_COLUMNS = {"submitted_at", "subject", "message"}
# Sinyale taşınmasına izin verilen ek sütunlar; geri kalanı (ad, e-posta, telefon...) atılır.
_ALLOWED_ATTRIBUTE_COLUMNS = ("ticket_id", "channel", "area")
_TITLE_FROM_MESSAGE_CHARS = 120


class SupportFormAdapter(Adapter):
    name = "support_form"
    # 1.1: görünmez karakterler maskeden önce atılır (`_common.mask_personal_data`).
    version = "1.1"

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        rows = _read_rows(raw.content)
        if rows is None or len(rows) != 2:
            return False
        header = {column.strip().lower() for column in rows[0]}
        return header >= _REQUIRED_COLUMNS

    def parse(self, raw: RawRecord) -> Signal:
        rows = _read_rows(raw.content)
        if rows is None or len(rows) != 2:
            raise ParseError("expected a CSV header line and exactly one data row")
        header = [column.strip().lower() for column in rows[0]]
        values = rows[1]
        if len(values) != len(header):
            raise ParseError(f"row has {len(values)} fields, header has {len(header)}")
        row = {column: value.strip() for column, value in zip(header, values, strict=True)}

        occurred_at = parse_timestamp(row.get("submitted_at"), "submitted_at")
        subject = mask_personal_data(row.get("subject", ""))
        message = mask_personal_data(row.get("message", ""))
        if not subject and not message:
            raise ParseError("both subject and message are empty")
        title = subject or message.splitlines()[0][:_TITLE_FROM_MESSAGE_CHARS]

        # Önce yapılandırılmış "area" sütunu, olmazsa konu + mesaj içinde arama.
        entity = self.entities.resolve(row.get("area"))
        if entity == UNKNOWN:
            entity = self.entities.find_in_text(subject, message)

        ticket_id = row.get("ticket_id") or None
        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=title,
            body=message,
            occurred_at=occurred_at,
            entity=entity,
            kind=kinds.COMPLAINT,
            attributes={column: (row.get(column) or None) for column in _ALLOWED_ATTRIBUTE_COLUMNS},
            dedup_key=f"{raw.source_id}:{ticket_id}" if ticket_id else None,
        )


def _read_rows(content: str) -> list[list[str]] | None:
    """CSV satırlarını okur (tırnak içindeki çok satırlı mesajlar dahil); okunamazsa None."""
    if not content.strip():
        return None
    try:
        rows = list(csv.reader(io.StringIO(content.strip())))
    except csv.Error:
        return None
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    return rows or None
