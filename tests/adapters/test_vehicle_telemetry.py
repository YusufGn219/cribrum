"""Araç telemetri adaptörü (otonom araç filosu paketi)."""

import json
from datetime import UTC, datetime

import pytest

from cribrum.adapters import AppLogAdapter, VehicleTelemetryAdapter, fleet_entities
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import RawRecord

RECEIVED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def line(**overrides):
    obj = {
        "ts": "2026-12-01T08:03:10+03:00",
        "vehicle_id": "av-017",
        "level": "ERROR",
        "subsystem": "teleop",
        "event": "link_lost",
        "message": "Uzaktan kumanda bağlantısı 12 sn yanıt vermedi",
        "speed_kmh": 18.5,
        "battery_pct": 64,
        "zone": "kampus-kuzey",
    }
    obj.update(overrides)
    return {k: v for k, v in obj.items() if v is not ...}


def run(obj_or_text, adapters=None):
    content = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
    raw = RawRecord(source_id="fleet-a", content=content, received_at=RECEIVED)
    return normalize(raw, adapters or [VehicleTelemetryAdapter(fleet_entities())])


def test_line_becomes_a_signal_with_the_common_schema():
    result = run(line())

    assert isinstance(result, Normalized)
    signal = result.signal
    assert signal.source_type == "vehicle_telemetry"
    assert signal.title == "av-017 teleop: Uzaktan kumanda bağlantısı 12 sn yanıt vermedi"
    assert (signal.entity, signal.kind) == ("teleop", "error")
    assert signal.occurred_at == datetime(2026, 12, 1, 5, 3, 10, tzinfo=UTC)
    assert signal.attributes == {
        "level": "error",
        "vehicle_id": "av-017",
        "subsystem": "teleop",
        "event": "link_lost",
        "speed_kmh": 18.5,
        "battery_pct": 64.0,
        "zone": "kampus-kuzey",
    }
    assert signal.dedup_key == "fleet-a:av-017:link_lost"


@pytest.mark.parametrize(
    ("level", "kind"),
    [("INFO", "info"), ("WARN", "warning"), ("error", "error"), ("CRITICAL", "outage")],
)
def test_level_gives_the_kind(level, kind):
    assert run(line(level=level)).signal.kind == kind


@pytest.mark.parametrize("subsystem", ["brakes", "drive"])
def test_error_in_a_safety_critical_subsystem_is_an_outage(subsystem):
    assert run(line(subsystem=subsystem, level="ERROR")).signal.kind == "outage"
    # Alt sistem adı tanınmıyorsa mesajdan çözülen varlık da aynı kuralı alır.
    word = {"brakes": "fren", "drive": "sürüş"}[subsystem]
    assert (
        run(line(subsystem="x9", level="ERROR", message=f"{word} hatası")).signal.kind == "outage"
    )


@pytest.mark.parametrize("subsystem", ["brakes", "drive"])
def test_lower_levels_in_a_safety_critical_subsystem_keep_their_kind(subsystem):
    assert run(line(subsystem=subsystem, level="WARN")).signal.kind == "warning"
    assert run(line(subsystem=subsystem, level="INFO")).signal.kind == "info"


@pytest.mark.parametrize("subsystem", ["teleop", "perception", "localization", "power"])
def test_error_elsewhere_stays_an_error(subsystem):
    assert run(line(subsystem=subsystem, level="ERROR")).signal.kind == "error"


def test_entity_comes_from_the_subsystem_then_from_the_text():
    assert run(line(subsystem="perception")).signal.entity == "perception"
    # Alt sistem adı tanınmıyorsa mesajdaki ad aranır; yoksa bilinmez.
    assert run(line(subsystem="x9", message="lidar kirli")).signal.entity == "perception"
    assert run(line(subsystem="x9", message="bir şey oldu")).signal.entity == "unknown"


def test_optional_fields_may_be_missing():
    signal = run(line(speed_kmh=..., battery_pct=..., zone=...)).signal

    assert signal.attributes["speed_kmh"] is None
    assert signal.attributes["zone"] is None


def test_personal_data_in_the_message_is_masked():
    signal = run(line(message="yolcu ayse@example.com ile 0532 123 45 67 aradı")).signal

    assert "ayse@example.com" not in signal.body and "0532" not in signal.body


@pytest.mark.parametrize(
    "bad",
    [
        line(ts="2026-12-01T08:03:10"),
        line(ts="dün"),
        line(level="LOUD"),
        line(vehicle_id=" "),
        line(speed_kmh="hızlı"),
        line(battery_pct=True),
    ],
)
def test_invalid_line_goes_to_quarantine_with_a_reason(bad):
    result = run(bad)

    assert isinstance(result, Rejected) and result.reason == "parse_error"
    assert result.adapter == "vehicle_telemetry"


def test_application_log_and_telemetry_do_not_recognize_each_other(entities):
    telemetry = line()
    app_log = {
        "ts": "2026-12-01T08:03:10+03:00",
        "level": "ERROR",
        "service": "payment-svc",
        "message": "sağlayıcı yanıt vermedi",
    }
    adapters = [VehicleTelemetryAdapter(fleet_entities()), AppLogAdapter(entities)]
    results = [run(obj, adapters) for obj in (telemetry, app_log)]

    assert [r.adapter for r in results] == ["vehicle_telemetry", "app_log"]


def test_multi_line_content_is_not_a_telemetry_line():
    text = json.dumps(line(), indent=2)

    assert isinstance(run(text), Rejected)
