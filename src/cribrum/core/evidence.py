"""Acil önceliğin kanıtı: "acil" yalnız kullanıcı yazısından geliyorsa makine kaynağı aranır.

Kullanıcı yazısı kandırılabilir (ör. "sistem tamamen çöktü" yazan form). Acil olay yine de
müdahaleye düşmeden kalmamalıdır: kanıt yoksa öncelik DÜŞMEZ, olay doğrulanmamış diye
insana yükseltilir.

- Makine kaynağı: `source_type` `app_log`, `status_page` ya da `vehicle_telemetry` (aracın
  kendi kaydı). Diğer her kaynak türü (`support_form`, `issue_tracker`, tanınmayan ad)
  kullanıcı yazısıdır.
- Bir makine kaynağı sinyali acil düzeyine kod kurallarıyla (kaynağın söylediği tür ya da
  ifade tabanı) ulaştıysa: `machine`.
- Aksi halde (yalnız kullanıcı yazısı acil diyorsa ya da makine sinyalinin acilliği yalnız
  modelin söylediği türden geliyorsa) kanıt aranır: bu sinyallerden birinin zamanına
  `EVIDENCE_WINDOW` içinde (önce ya da sonra), aynı olayda ya da aynı varlıkta (`unknown`
  değil, başka olayda) bir makine kaynağının `outage`, `degradation` ya da `error`
  bildirmesi. Bulunursa `verified`, yoksa `unverified`.
- Başka kullanıcıların aynı şikâyeti kanıt değildir: yalnız makine kaynağı sayılır.
- Kanıtın türü kaynağın söylediği türdür; modelin söylediği tür kanıt olamaz.

Başka olaylardaki kanıt veritabanında aranır (`store.find_corroborated_elsewhere`); bu
modül veritabanı bilmez.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Literal, Protocol

from cribrum.core import kinds

MACHINE_SOURCE_TYPES = frozenset({"app_log", "status_page", "vehicle_telemetry"})
EVIDENCE_KINDS = frozenset({kinds.OUTAGE, kinds.DEGRADATION, kinds.ERROR})
# Ayar sabiti: kullanıcı sinyalinden en çok bu kadar önce ya da sonra gelen makine
# bildirimi kanıt sayılır.
EVIDENCE_WINDOW = timedelta(minutes=60)

UrgencyEvidence = Literal["machine", "verified", "unverified"]


class EvidenceFacts(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def source_type(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def time(self) -> datetime: ...


def is_machine(source_type: str) -> bool:
    return source_type in MACHINE_SOURCE_TYPES


def is_machine_report(signal: EvidenceFacts) -> bool:
    """Kanıt olabilecek sinyal: makine kaynağı hata ya da kesinti bildiriyor."""
    return is_machine(signal.source_type) and signal.kind in EVIDENCE_KINDS


def urgency_evidence(
    signals: Sequence[EvidenceFacts],
    urgent: Sequence[int],
    *,
    by_code: Collection[int],
    corroborated_elsewhere: Collection[str] = (),
) -> UrgencyEvidence:
    """Acil önceliğin kanıt durumu.

    `urgent`: olay önceliğine (acil) ulaşan sinyallerin `signals` içindeki sırası.
    `by_code`: `urgent` içinden, acil düzeyine model türü olmadan ulaşanların sırası.
    `corroborated_elsewhere`: başka bir olayda aynı varlık için pencere içinde makine
    bildirimi bulunan sinyallerin kimlikleri.
    """
    if not urgent:
        raise ValueError("urgent must name at least one signal")
    chosen = [signals[i] for i in urgent]
    if any(is_machine(signals[i].source_type) for i in urgent if i in by_code):
        return "machine"
    reports = [signal for signal in signals if is_machine_report(signal)]
    for signal in chosen:
        if signal.id in corroborated_elsewhere:
            return "verified"
        if any(abs(report.time - signal.time) <= EVIDENCE_WINDOW for report in reports):
            return "verified"
    return "unverified"
