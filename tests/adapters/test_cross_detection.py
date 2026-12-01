"""Çapraz tanıma: her örnek kaydı tam olarak bir adaptör tanır, doğru adaptör çevirir."""

from cribrum.adapters import default_adapters
from cribrum.core.adapter import Normalized, normalize


def test_every_fixture_record_is_detected_by_exactly_one_adapter(entities, all_fixture_records):
    adapters = default_adapters(entities)

    for source_type, records in all_fixture_records.items():
        assert records, f"no fixtures for {source_type}"
        for record in records:
            matching = [a.name for a in adapters if a.detect(record)]
            assert matching == [source_type], (record.locator, record.content[:80], matching)


def test_default_adapters_normalize_every_fixture(entities, all_fixture_records):
    adapters = default_adapters(entities)

    for source_type, records in all_fixture_records.items():
        for record in records:
            result = normalize(record, adapters)
            assert isinstance(result, Normalized), result
            assert result.signal.source_type == source_type


def test_default_adapters_load_the_default_entity_file():
    names = [adapter.name for adapter in default_adapters()]

    assert names == [
        "status_page",
        "vehicle_telemetry",
        "app_log",
        "depot_report",
        "fleet_support_form",
        "support_form",
        "issue_tracker",
    ]
