"""Durum sayfası adaptörü."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from cribrum.adapters import StatusPageAdapter
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import TITLE_MAX_CHARS, RawRecord

T0 = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


def incident(**overrides):
    obj = {
        "id": "inc-1",
        "name": "Payment API degraded",
        "status": "investigating",
        "impact": "minor",
        "created_at": "2026-11-20T14:00:00+03:00",
        "updated_at": "2026-11-20T14:10:00+03:00",
        "components": [{"name": "Payment API"}],
        "incident_updates": [
            {"body": "ilk güncelleme", "created_at": "2026-11-20T14:00:00+03:00"},
            {"body": "son güncelleme", "created_at": "2026-11-20T14:10:00+03:00"},
        ],
    }
    obj.update(overrides)
    return obj


def run(entities, obj_or_text, *, received_at=T0):
    content = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
    raw = RawRecord(source_id="status-a", content=content, received_at=received_at)
    return normalize(raw, [StatusPageAdapter(entities)])


def test_fixture_incident_is_mapped(entities, all_fixture_records):
    raw = all_fixture_records["status_page"][0]

    result = normalize(raw, [StatusPageAdapter(entities)])

    assert isinstance(result, Normalized)
    s = result.signal
    assert s.title == "Ödeme API'sinde yüksek hata oranı"
    assert s.body.startswith("Sorun bulundu")  # en son güncelleme
    assert s.entity == "payment"
    assert s.kind == "outage"
    assert s.dedup_key == "synthetic-status_page:inc-7f3k2p"
    assert s.occurred_at == datetime(2026, 11, 20, 10, 58, tzinfo=UTC)  # started_at, UTC
    assert s.attributes["status"] == "identified"
    assert s.attributes["components"] == "Payment API"
    assert s.source_type == "status_page"


def test_fixture_maintenance_is_maintenance(entities, all_fixture_records):
    result = normalize(all_fixture_records["status_page"][1], [StatusPageAdapter(entities)])

    assert result.signal.kind == "maintenance"
    assert result.signal.entity == "database"


@pytest.mark.parametrize(
    ("impact", "kind"),
    [("critical", "outage"), ("major", "outage"), ("minor", "degradation"), ("none", "info")],
)
def test_impact_maps_to_kind(entities, impact, kind):
    assert run(entities, incident(impact=impact)).signal.kind == kind


def test_unknown_impact_is_unknown_kind(entities):
    assert run(entities, incident(impact="weird")).signal.kind == "unknown"


def test_latest_update_wins_regardless_of_order(entities):
    assert run(entities, incident()).signal.body == "son güncelleme"


def test_no_updates_gives_empty_body(entities):
    assert run(entities, incident(incident_updates=[])).signal.body == ""


def test_component_alias_resolves_entity_and_unknown_component_falls_back_to_title(entities):
    assert run(entities, incident(components=[{"name": "Shipping"}])).signal.entity == "payment"
    unknown = incident(name="Kargo gecikmesi", components=[{"name": "Shipping"}])
    assert run(entities, unknown).signal.entity == "unknown"


@pytest.mark.parametrize("missing", ["name", "status", "impact", "id"])
def test_missing_required_value_is_a_parse_error(entities, missing):
    result = run(entities, incident(**{missing: ""}))

    assert isinstance(result, Rejected)
    assert result.reason == "parse_error"


def test_missing_required_key_is_not_recognized(entities):
    obj = incident()
    del obj["impact"]

    assert run(entities, obj).reason == "no_adapter"


@pytest.mark.parametrize("content", ['{"id": "inc-1", "name": ', "", "   ", "[]"])
def test_broken_or_empty_input_is_rejected_not_crashed(entities, content):
    assert isinstance(run(entities, content), Rejected)


def test_naive_created_at_is_a_parse_error(entities):
    result = run(entities, incident(created_at="2026-11-20T14:00:00"))

    assert result.reason == "parse_error"
    assert "without timezone" in result.detail


def test_bad_incident_updates_shape_is_a_parse_error(entities):
    assert run(entities, incident(incident_updates=None)).reason == "parse_error"
    assert run(entities, incident(incident_updates=["metin"])).reason == "parse_error"


def test_offset_times_become_utc(entities):
    s = run(entities, incident()).signal

    assert s.occurred_at == datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    assert s.attributes["updated_at"] == "2026-11-20T14:10:00+03:00"


def test_long_title_is_truncated(entities):
    s = run(entities, incident(name="Ş" * (TITLE_MAX_CHARS + 20))).signal

    assert len(s.title) == TITLE_MAX_CHARS
    assert s.truncated is True


def test_same_record_later_keeps_id_updated_record_gets_new_id_same_incident(entities):
    first = run(entities, incident())
    again = run(entities, incident(), received_at=T0 + timedelta(hours=2))
    updated = run(entities, incident(status="resolved", updated_at="2026-11-20T15:00:00+03:00"))

    assert first.signal.id == again.signal.id
    assert updated.signal.id != first.signal.id
    assert updated.signal.dedup_key == first.signal.dedup_key
