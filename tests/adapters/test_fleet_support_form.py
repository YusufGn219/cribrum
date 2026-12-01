"""Filo destek formu ve adaptörlerin acil ipucu: ortak biçime filo eklemesi çekirdeğe dokunmaz."""

from datetime import UTC, datetime

import pytest

from cribrum.adapters import (
    DepotReportAdapter,
    FleetSupportFormAdapter,
    SupportFormAdapter,
    default_adapters,
    fleet_entities,
    urgent_note_resolver,
)
from cribrum.adapters.fleet_support_form import FLEET_SUPPORT_SOURCE_IDS
from cribrum.core.adapter import Normalized, normalize
from cribrum.core.schema import RawRecord
from cribrum.packs import load_pack

CSV = (
    "ticket_id,submitted_at,channel,subject,message\n"
    "F-1,2026-12-01T08:00:00+03:00,form,Sensör uyarısı,Lidar ekranında uyarı çıktı\n"
)
FLEET = FLEET_SUPPORT_SOURCE_IDS[0]


def raw(source_id: str, content: str = CSV) -> RawRecord:
    return RawRecord(
        source_id=source_id, content=content, received_at=datetime(2026, 12, 1, 9, tzinfo=UTC)
    )


def test_fleet_source_ids_are_the_ones_of_the_fleet_pack():
    assert set(FLEET_SUPPORT_SOURCE_IDS) <= set(load_pack("fleet").source_ids)


def test_the_same_csv_goes_to_the_fleet_adapter_only_from_a_fleet_source():
    fleet = normalize(raw(FLEET), default_adapters())
    other = normalize(raw("shop-support"), default_adapters())

    assert isinstance(fleet, Normalized) and isinstance(other, Normalized)
    assert (fleet.adapter, other.adapter) == ("fleet_support_form", "support_form")
    # Biçim ve kaynak türü aynı: yalnız takma ad dosyası ve ipucu farklıdır.
    assert fleet.signal.source_type == other.signal.source_type == "support_form"
    assert fleet.signal.entity == "perception" and other.signal.entity == "unknown"


def test_fleet_adapter_ignores_other_sources_and_other_formats():
    adapter = FleetSupportFormAdapter(fleet_entities())

    assert adapter.detect(raw(FLEET))
    assert not adapter.detect(raw("shop-support"))
    assert not adapter.detect(raw(FLEET, '{"a": 1}'))


def test_the_shared_adapter_has_no_fleet_knowledge():
    assert not getattr(SupportFormAdapter, "urgent_note", "")
    assert not hasattr(SupportFormAdapter, "source_ids")


@pytest.fixture(scope="module")
def note_for():
    return urgent_note_resolver(default_adapters())


def test_note_comes_from_the_adapter_by_source_label(note_for):
    assert note_for(FLEET, "support_form") == FleetSupportFormAdapter.urgent_note
    # Ortak biçim başka bir kaynaktan gelince ipucu yok.
    assert note_for("shop-support", "support_form") == ""


def test_note_comes_from_the_adapter_by_source_type(note_for):
    # Depo raporunun kaynak etiketi ne olursa olsun kendi biçiminin ipucu gelir.
    assert note_for("any-depot", "depot_report") == DepotReportAdapter.urgent_note


def test_formats_without_a_note_get_none(note_for):
    assert note_for("x", "app_log") == note_for("x", "vehicle_telemetry") == ""
