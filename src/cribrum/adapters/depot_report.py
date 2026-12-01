"""Depo / saha bakım raporu adaptörü (otonom araç filosu paketi; bir JSON nesnesi = bir kayıt).

Beklenen alanlar: `report_id`, `reported_at` (saat dilimli ISO 8601), `vehicle_id`, `note`
(teknisyenin serbest metni). İsteğe bağlı: `severity` (`low`, `medium`, `high`), `location`.

Rapor insan yazısıdır, makine kaynağı değildir. Bakım raporu bir arızayı anlatır, bu yüzden
"bilgi" olamaz: ciddiyet verilmişse tür buradan gelir (`high` ve `medium` hata, `low` uyarı);
verilmemişse tür bilinmez ve modele kalır.
Not metnindeki e-posta ve telefon maskelenir; kişi adları bulunamaz.
"""

from __future__ import annotations

from cribrum.adapters._common import (
    mask_personal_data,
    optional_str,
    parse_timestamp,
    require_str,
    try_json_object,
)
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import EntityMap
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "depot_report"

_REQUIRED_KEYS = {"report_id", "reported_at", "vehicle_id", "note"}
_SEVERITY_KIND = {"high": kinds.ERROR, "medium": kinds.ERROR, "low": kinds.WARNING}
_TITLE_CHARS = 200


class DepotReportAdapter(Adapter):
    name = "depot_report"
    version = "1.0"
    source_type = SOURCE_TYPE
    # "Beklemez" tanımına eklenen, bu biçime özgü ipucu (istem kuralına bkz. `triage.prompt`).
    # Servis dışı bırakmak tek başına acil değildir (olağan bir müdahaledir); ölçümde bu ifade iki
    # kaydı yanlışlıkla acil yaptı (2026-12-02).
    urgent_note = (
        "Bu kayıt otonom araç filosunun bakım notu. Yolcunun ya da çevredekilerin güvenliğini "
        "şimdi tehlikeye atan bir durum (fren ya da direksiyon kaybı, çarpma) anlatılıyorsa true; "
        "arıza giderilmiş, planlı bakım, aşınma ya da yedeği olan bir parça sorunu false."
    )

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        obj = try_json_object(raw.content)
        return obj is not None and obj.keys() >= _REQUIRED_KEYS

    def parse(self, raw: RawRecord) -> Signal:
        obj = try_json_object(raw.content)
        if obj is None:
            raise ParseError("content is not a JSON object")

        report_id = require_str(obj, "report_id")
        vehicle_id = require_str(obj, "vehicle_id")
        occurred_at = parse_timestamp(obj.get("reported_at"), "reported_at")
        note = mask_personal_data(require_str(obj, "note"))
        severity = optional_str(obj, "severity")
        if severity is None:
            kind = kinds.UNKNOWN
        elif severity.lower() in _SEVERITY_KIND:
            kind = _SEVERITY_KIND[severity.lower()]
        else:
            raise ParseError(f"unknown severity: {severity!r}")

        first_line = note.strip().splitlines()[0][:_TITLE_CHARS]
        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=f"{vehicle_id}: {first_line}",
            body=note,
            occurred_at=occurred_at,
            entity=self.entities.find_in_text(note),
            kind=kind,
            attributes={
                "report_id": report_id,
                "vehicle_id": vehicle_id,
                "severity": severity.lower() if severity else None,
                "location": optional_str(obj, "location"),
            },
            dedup_key=f"{raw.source_id}:{report_id}",
        )
