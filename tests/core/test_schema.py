"""Ortak şema: zaman kuralları, kimlik, kırpma, katı alanlar ve JSON gidiş-dönüşü."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from cribrum.core.schema import (
    BODY_MAX_CHARS,
    TITLE_MAX_CHARS,
    Provenance,
    RawRecord,
    Signal,
    stable_hash,
)

ISTANBUL = timezone(timedelta(hours=3))
T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
PROV = Provenance(adapter="fake", adapter_version="1.0", method="deterministic")


def raw(content="payload", *, source_id="src-a", received_at=T0, locator=None):
    return RawRecord(source_id=source_id, content=content, received_at=received_at, locator=locator)


def signal(**overrides):
    base = raw()
    fields = dict(
        raw_ref=base.raw_id,
        source_id=base.source_id,
        source_type="status_page",
        received_at=T0,
        title="Payment API degraded",
        confidence=1.0,
        provenance=PROV,
    )
    fields.update(overrides)
    return Signal(**fields)


# --- Zaman ---------------------------------------------------------------


def test_naive_received_at_is_rejected_on_raw_record():
    with pytest.raises(ValidationError):
        raw(received_at=datetime(2026, 11, 26, 12, 0))


@pytest.mark.parametrize("field", ["received_at", "occurred_at"])
def test_naive_datetimes_are_rejected_on_signal(field):
    with pytest.raises(ValidationError):
        signal(**{field: datetime(2026, 11, 26, 12, 0)})


def test_offset_times_are_converted_to_utc():
    local = datetime(2026, 11, 26, 15, 0, tzinfo=ISTANBUL)

    s = signal(received_at=local, occurred_at=local)

    assert s.received_at == T0 and s.received_at.utcoffset() == timedelta(0)
    assert s.occurred_at == T0 and s.occurred_at.utcoffset() == timedelta(0)
    assert raw(received_at=local).received_at.utcoffset() == timedelta(0)


def test_occurred_at_may_be_unknown():
    assert signal().occurred_at is None


# --- Ham kayıt kimliği -----------------------------------------------------


def test_same_content_arriving_later_keeps_the_same_id():
    first = raw(received_at=T0)
    later = raw(received_at=T0 + timedelta(hours=5))

    assert first.raw_id == later.raw_id


def test_updated_content_gets_a_new_id():
    assert raw("status: investigating").raw_id != raw("status: resolved").raw_id


def test_same_content_from_another_source_gets_a_new_id():
    assert raw(source_id="src-a").raw_id != raw(source_id="src-b").raw_id


def test_identical_rows_at_different_locations_stay_separate():
    row_41 = raw("same complaint", locator="forms.csv:41")
    row_42 = raw("same complaint", locator="forms.csv:42")

    assert row_41.raw_id != row_42.raw_id
    assert row_41.raw_id != raw("same complaint").raw_id


def test_empty_content_is_stored_not_rejected():
    assert raw("").content == ""


def test_stable_hash_separates_part_boundaries():
    assert stable_hash("ab", "c") != stable_hash("a", "bc")


# --- Sinyal kimliği --------------------------------------------------------


def test_signal_id_is_derived_from_raw_ref():
    assert signal().id == signal().id
    assert signal().id != signal(raw_ref=raw("other").raw_id).id


def test_foreign_signal_id_is_rejected():
    with pytest.raises(ValidationError, match="derived from raw_ref"):
        signal(id="0" * 64)


def test_bad_raw_ref_is_rejected():
    with pytest.raises(ValidationError):
        signal(raw_ref="not-a-hash")


# --- Metin -----------------------------------------------------------------


def test_title_is_stripped_and_must_not_be_empty():
    assert signal(title="  Disk full  ").title == "Disk full"
    with pytest.raises(ValidationError):
        signal(title="   ")


def test_text_at_the_limit_is_not_truncated():
    s = signal(title="t" * TITLE_MAX_CHARS, body="b" * BODY_MAX_CHARS)

    assert s.truncated is False


def test_long_title_and_body_are_clipped_and_flagged():
    s = signal(title="t" * (TITLE_MAX_CHARS + 1), body="b" * (BODY_MAX_CHARS + 50))

    assert len(s.title) == TITLE_MAX_CHARS
    assert len(s.body) == BODY_MAX_CHARS
    assert s.truncated is True


def test_turkish_characters_survive_and_count_as_single_characters():
    text = "Ödeme sisteminde ğüşıöç İĞÜŞÖÇ hatası"
    long_body = "ş" * (BODY_MAX_CHARS + 10)

    s = signal(title=text, body=long_body)

    assert s.title == text
    assert s.body == "ş" * BODY_MAX_CHARS


# --- Katı alanlar ------------------------------------------------------------


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        signal(severity="high")


@pytest.mark.parametrize("value", [-0.1, 1.1])
def test_confidence_must_be_between_zero_and_one(value):
    with pytest.raises(ValidationError):
        signal(confidence=value)


@pytest.mark.parametrize("value", ["Status Page", "1abc", "status-page", ""])
def test_source_type_must_be_a_slug(value):
    with pytest.raises(ValidationError):
        signal(source_type=value)


def test_entity_and_kind_default_to_unknown():
    s = signal()

    assert (s.entity, s.kind) == ("unknown", "unknown")


def test_llm_fallback_provenance_requires_a_model():
    with pytest.raises(ValidationError):
        Provenance(adapter="llm", adapter_version="1.0", method="llm_fallback")

    ok = Provenance(adapter="llm", adapter_version="1.0", method="llm_fallback", model="qwen")
    assert ok.model == "qwen"


def test_deterministic_provenance_must_not_name_a_model():
    with pytest.raises(ValidationError):
        Provenance(adapter="fake", adapter_version="1.0", method="deterministic", model="qwen")


def test_signal_is_immutable():
    s = signal()

    with pytest.raises(ValidationError):
        s.title = "changed"


# --- JSON gidiş-dönüşü (depoya yazıp geri okumak için) -----------------------


def test_signal_survives_a_json_round_trip():
    original = signal(
        title="t" * (TITLE_MAX_CHARS + 5),
        body="Ödeme API 503 döndü",
        occurred_at=datetime(2026, 11, 26, 14, 59, tzinfo=ISTANBUL),
        entity="payment",
        kind="outage",
        attributes={"status_code": 503, "region": "eu", "retry": True, "note": None},
        dedup_key="incident-123",
    )

    restored = Signal.model_validate_json(original.model_dump_json())

    assert restored == original
    assert restored.truncated is True
