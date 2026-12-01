"""Otonom araç filosunun destek formu: ortak destek formu adaptörünün filoya bağlı örneği.

Biçim ortak destek formuyla aynıdır (aynı CSV), bu yüzden yalnız filonun kaynak etiketlerinden
gelen kayıtları tanır (`source_ids`) ve ortak adaptörden önce denenir. Fark iki şeydir: filo
takma adlarıyla varlık çözer ve "beklemez" tanımına filonun güvenlik ölçütünü ekler
(`urgent_note`). Sinyalin `source_type` değeri yine `support_form`'dur.

Ortak adaptörde filoya özgü hiçbir şey yoktur; filo eklemesi tamamen buradadır.
"""

from __future__ import annotations

from collections.abc import Collection

from cribrum.adapters.support_form import SOURCE_TYPE, SupportFormAdapter
from cribrum.core.entities import EntityMap
from cribrum.core.schema import RawRecord

# Filo paketinin destek formu kaynağı (`packs/fleet/runbooks.toml` `source_ids` ile aynı olmalı;
# bir test ikisini karşılaştırır).
FLEET_SUPPORT_SOURCE_IDS = ("synthetic-fleet_support",)

URGENT_NOTE = (
    "Bu kayıt otonom araç filosundan. Bir yolcunun, yayanın ya da başka bir yol kullanıcısının "
    "can güvenliği tehlikeye girdiyse (çarpma, ucuz atlatılan kaza, yolda duran araçta "
    "yolcu), kimse yaralanmasa da true. Yalnız konfor, gecikme ya da uygulama sorunu false."
)


class FleetSupportFormAdapter(SupportFormAdapter):
    name = "fleet_support_form"
    version = "1.0"
    source_type = SOURCE_TYPE
    urgent_note = URGENT_NOTE

    def __init__(
        self, entities: EntityMap, source_ids: Collection[str] = FLEET_SUPPORT_SOURCE_IDS
    ) -> None:
        super().__init__(entities)
        self.source_ids = frozenset(source_ids)

    def detect(self, raw: RawRecord) -> bool:
        return raw.source_id in self.source_ids and super().detect(raw)
