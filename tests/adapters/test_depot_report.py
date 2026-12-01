"""Depo / saha bakım raporu adaptörü (otonom araç filosu paketi)."""

import json
from datetime import UTC, datetime

import pytest

from cribrum.adapters import DepotReportAdapter, fleet_entities
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import RawRecord

RECEIVED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def report(**overrides):
    obj = {
        "report_id": "DR-2041",
        "reported_at": "2026-12-01T08:10:00+03:00",
        "vehicle_id": "av-017",
        "severity": "high",
        "note": "Lidar camı çamurlu, araç dönüşte yavaşladı.\nTemizlendi, tekrar izlenecek.",
        "location": "depo-2",
    }
    obj.update(overrides)
    return {k: v for k, v in obj.items() if v is not ...}


def run(obj):
    raw = RawRecord(source_id="fleet-d", content=json.dumps(obj), received_at=RECEIVED)
    return normalize(raw, [DepotReportAdapter(fleet_entities())])


def test_report_becomes_a_signal_with_the_common_schema():
    result = run(report())

    assert isinstance(result, Normalized)
    signal = result.signal
    assert signal.source_type == "depot_report"
    assert signal.title == "av-017: Lidar camı çamurlu, araç dönüşte yavaşladı."
    assert "Temizlendi" in signal.body
    assert (signal.entity, signal.kind) == ("perception", "error")
    assert signal.occurred_at == datetime(2026, 12, 1, 5, 10, tzinfo=UTC)
    assert signal.attributes == {
        "report_id": "DR-2041",
        "vehicle_id": "av-017",
        "severity": "high",
        "location": "depo-2",
    }
    assert signal.dedup_key == "fleet-d:DR-2041"


@pytest.mark.parametrize(
    ("severity", "kind"),
    [("high", "error"), ("MEDIUM", "error"), ("low", "warning"), (..., "unknown")],
)
def test_severity_gives_the_kind_and_a_missing_one_leaves_it_to_the_model(severity, kind):
    assert run(report(severity=severity)).signal.kind == kind


def test_entity_is_unknown_when_the_note_names_several_subsystems():
    signal = run(report(note="Lidar ve fren sesi kontrol edildi")).signal

    assert signal.entity == "unknown"


def test_personal_data_in_the_note_is_masked():
    signal = run(report(note="Sürücü 0532 123 45 67 numarasından aradı")).signal

    assert "0532" not in signal.body


@pytest.mark.parametrize(
    "bad",
    [
        report(reported_at="2026-12-01T08:10:00"),
        report(severity="kritik"),
        report(note="  "),
        report(vehicle_id=...),
    ],
)
def test_invalid_report_is_not_silently_dropped(bad):
    result = run(bad)

    assert isinstance(result, Rejected)
    assert result.reason in {"parse_error", "no_adapter"}
