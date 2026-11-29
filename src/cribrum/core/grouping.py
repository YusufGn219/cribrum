"""Gruplama kuralı: sinyalleri olaylara (incident) böler. Veritabanı bilmez.

Sinyaller (zaman, sinyal kimliği) sırasıyla işlenir; zaman `occurred_at`, yoksa
`received_at`'tir. Bir sinyal bir olaya şu durumlarda katılır:
- olaydaki bir sinyalle aynı (boş olmayan) `dedup_key`'e sahipse (süre sınırı yok), ya da
- varlığı ('unknown' değil) olayın varlıkları arasındaysa ve zamanı olayın SON sinyalinden
  en çok 15 dakika (dahil) sonraysa. Tür aranmaz.
Birden çok olaya uyan sinyal o olayları birleştirir. Olay kimliği ilk sinyalin kimliğinden
türetilir. Sonuç sinyallerin veriliş sırasına bağlı değildir.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from cribrum.core import kinds as signal_kinds
from cribrum.core.entities import UNKNOWN as UNKNOWN_ENTITY
from cribrum.core.schema import stable_hash

GROUPING_WINDOW = timedelta(minutes=15)
INCIDENT_ID_VERSION = "incident/v1"


@dataclass(frozen=True)
class SignalPoint:
    """Sinyalin gruplamaya giren alanları."""

    id: str
    time: datetime
    entity: str
    kind: str
    source_type: str
    dedup_key: str | None


@dataclass(frozen=True)
class IncidentRow:
    """`incidents` tablosundaki bir satır (`grouped_at` hariç)."""

    id: str
    first_at: datetime
    last_at: datetime
    signal_count: int
    entities: tuple[str, ...]
    source_types: tuple[str, ...]
    kinds: tuple[str, ...]
    needs_triage: bool


@dataclass(frozen=True)
class Incident:
    id: str
    first_at: datetime
    last_at: datetime
    entities: tuple[str, ...]
    source_types: tuple[str, ...]
    kinds: tuple[str, ...]
    # (zaman, kimlik) sırasıyla.
    signal_ids: tuple[str, ...]

    def to_row(self, stored: IncidentRow | None, inherited_triage: bool = False) -> IncidentRow:
        """Saklanacak satır. `stored`, aynı kimlikli eski satırdır (yoksa olay yenidir).

        `needs_triage` ("yeni bilgi" kuralı): yeni olayda açık; var olan olayda yeni kaynak
        türü ya da yeni tür geldiyse açık, yoksa saklanan değer korunur.

        `inherited_triage`: üye sinyallerden birinin şu an bağlı olduğu saklanan olayda bayrak
        açık. Birleşmede yok olan olayın bayrağı kaybolmasın diye bu olay da açık olur.
        """
        needs_triage = (
            inherited_triage
            or stored is None
            or not set(self.source_types) <= set(stored.source_types)
            or not set(self.kinds) <= set(stored.kinds)
            or stored.needs_triage
        )
        return IncidentRow(
            id=self.id,
            first_at=self.first_at,
            last_at=self.last_at,
            signal_count=len(self.signal_ids),
            entities=self.entities,
            source_types=self.source_types,
            kinds=self.kinds,
            needs_triage=needs_triage,
        )


@dataclass
class _Group:
    """Kurulmakta olan olay."""

    members: list[SignalPoint] = field(default_factory=list)
    entities: set[str] = field(default_factory=set)
    keys: set[str] = field(default_factory=set)
    last_at: datetime | None = None


def group_points(points: Iterable[SignalPoint]) -> list[Incident]:
    """Tüm sinyalleri baştan gruplar; olaylar ilk sinyallerinin sırasıyla döner."""
    groups: dict[int, _Group] = {}
    by_key: dict[str, int] = {}
    # Yalnız bilinen varlıklar: 'unknown' varlık eşleştirmesine girmez.
    by_entity: dict[str, set[int]] = {}

    for number, point in enumerate(sorted(points, key=_order)):
        matched: set[int] = set()
        if point.dedup_key is not None and point.dedup_key in by_key:
            matched.add(by_key[point.dedup_key])
        if point.entity != UNKNOWN_ENTITY:
            matched.update(
                g
                for g in by_entity.get(point.entity, ())
                if point.time - groups[g].last_at <= GROUPING_WINDOW
            )

        if matched:
            target = max(matched, key=lambda g: len(groups[g].members))
        else:
            target = number
            groups[target] = _Group()
        group = groups[target]

        for other in matched - {target}:
            absorbed = groups.pop(other)
            group.members.extend(absorbed.members)
            group.entities |= absorbed.entities
            group.keys |= absorbed.keys
            for key in absorbed.keys:
                by_key[key] = target
            for entity in absorbed.entities - {UNKNOWN_ENTITY}:
                by_entity[entity].discard(other)
                by_entity[entity].add(target)

        group.members.append(point)
        group.entities.add(point.entity)
        # Zaman sırasıyla işlendiği için eklenen sinyal olayın son sinyalidir.
        group.last_at = point.time
        if point.dedup_key is not None:
            group.keys.add(point.dedup_key)
            by_key[point.dedup_key] = target
        if point.entity != UNKNOWN_ENTITY:
            by_entity.setdefault(point.entity, set()).add(target)

    incidents = [_finish(group) for group in groups.values()]
    incidents.sort(key=lambda incident: (incident.first_at, incident.signal_ids[0]))
    return incidents


def _order(point: SignalPoint) -> tuple[datetime, str]:
    return point.time, point.id


def _finish(group: _Group) -> Incident:
    members = sorted(group.members, key=_order)
    return Incident(
        id=stable_hash(INCIDENT_ID_VERSION, members[0].id),
        first_at=members[0].time,
        last_at=members[-1].time,
        entities=tuple(sorted(group.entities)),
        source_types=tuple(sorted({m.source_type for m in members})),
        kinds=tuple(sorted({m.kind for m in members} - {signal_kinds.UNKNOWN})),
        signal_ids=tuple(m.id for m in members),
    )
