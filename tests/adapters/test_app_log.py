"""Uygulama logu adaptörü."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from cribrum.adapters import AppLogAdapter
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import BODY_MAX_CHARS, RawRecord

T0 = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


def line(**overrides):
    obj = {
        "ts": "2026-11-20T13:58:04+03:00",
        "level": "ERROR",
        "service": "payment-svc",
        "event": "provider_timeout",
        "message": "Ödeme sağlayıcısı yanıt vermedi",
    }
    obj.update(overrides)
    return {k: v for k, v in obj.items() if v is not ...}


def run(entities, obj_or_text, *, received_at=T0):
    content = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
    raw = RawRecord(source_id="logs-a", content=content, received_at=received_at)
    return normalize(raw, [AppLogAdapter(entities)])


def test_fixture_lines_are_all_normalized(entities, all_fixture_records):
    results = [normalize(r, [AppLogAdapter(entities)]) for r in all_fixture_records["app_log"]]

    assert all(isinstance(r, Normalized) for r in results)
    first = results[0].signal
    assert first.title == "payment-svc: Ödeme sağlayıcısı 10 sn içinde yanıt vermedi"
    assert first.entity == "payment"
    assert first.kind == "error"
    assert first.occurred_at == datetime(2026, 11, 20, 10, 58, 4, tzinfo=UTC)
    assert first.attributes["status_code"] == 504
    assert first.dedup_key == "synthetic-app_log:payment-svc:provider_timeout"


def test_repeated_event_shares_dedup_key_but_not_id(all_fixture_records, entities):
    a, b = (normalize(r, [AppLogAdapter(entities)]) for r in all_fixture_records["app_log"][:2])

    assert a.signal.dedup_key == b.signal.dedup_key
    assert a.signal.id != b.signal.id


def test_multiline_message_uses_first_line_as_title(all_fixture_records, entities):
    s = normalize(all_fixture_records["app_log"][4], [AppLogAdapter(entities)]).signal

    assert s.title == "inventory-svc: Stok senkronizasyonu durdu"
    assert "kuyruk 12.000" in s.body
    assert s.entity == "unknown"
    assert s.dedup_key is None  # event yok


@pytest.mark.parametrize(
    ("level", "kind"),
    [
        ("DEBUG", "info"),
        ("info", "info"),
        ("WARN", "warning"),
        ("Warning", "warning"),
        ("ERROR", "error"),
        ("CRITICAL", "error"),
        ("FATAL", "error"),
    ],
)
def test_level_maps_to_kind(entities, level, kind):
    assert run(entities, line(level=level)).signal.kind == kind


def test_unknown_level_is_a_parse_error(entities):
    assert run(entities, line(level="LOUD")).reason == "parse_error"


def test_naive_timestamp_is_rejected_not_guessed(entities):
    result = run(entities, line(ts="2026-11-20T13:58:04"))

    assert result.reason == "parse_error"
    assert "without timezone" in result.detail


@pytest.mark.parametrize("field", ["service", "message", "ts"])
def test_empty_required_value_is_a_parse_error(entities, field):
    assert run(entities, line(**{field: ""})).reason == "parse_error"


def test_missing_required_key_is_not_recognized(entities):
    assert run(entities, line(service=...)).reason == "no_adapter"


def test_non_integer_status_code_is_a_parse_error(entities):
    assert run(entities, line(status_code="504")).reason == "parse_error"


@pytest.mark.parametrize("content", ['{"ts": "2026-11-20', "", "\n", "not json"])
def test_broken_or_empty_input_is_rejected_not_crashed(entities, content):
    assert isinstance(run(entities, content), Rejected)


def test_multiline_content_is_not_a_log_line(entities):
    two_lines = json.dumps(line()) + "\n" + json.dumps(line())

    assert run(entities, two_lines).reason == "no_adapter"


def test_turkish_and_long_message(entities):
    s = run(entities, line(message="Çöküş: ğüşıöç İĞÜŞÖÇ " + "x" * BODY_MAX_CHARS)).signal

    assert s.title.startswith("payment-svc: Çöküş: ğüşıöç İĞÜŞÖÇ")
    assert len(s.body) == BODY_MAX_CHARS
    assert s.truncated is True


def test_same_line_arriving_later_keeps_its_id(entities):
    first = run(entities, line())
    later = run(entities, line(), received_at=T0 + timedelta(days=3))

    assert first.signal.id == later.signal.id
