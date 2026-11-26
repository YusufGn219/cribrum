"""Adaptör arayüzü: normalize() asla çökmez; çıktı ya geçerli sinyal ya da nedenli ret."""

from datetime import UTC, datetime, timedelta

import pytest

from cribrum.core.adapter import (
    DETAIL_MAX_CHARS,
    Adapter,
    Normalized,
    ParseError,
    Rejected,
    normalize,
)
from cribrum.core.schema import RawRecord, Signal

T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def raw(content, *, received_at=T0, source_id="src-a"):
    return RawRecord(source_id=source_id, content=content, received_at=received_at)


class PipeAdapter(Adapter):
    """Sahte adaptör: "OK|<başlık>" biçimini tanır."""

    name = "pipe"
    version = "1.0"

    def detect(self, raw):
        return raw.content.startswith("OK|")

    def parse(self, raw):
        title = raw.content.split("|", 1)[1]
        if not title:
            raise ParseError("missing title")
        return self.build_signal(raw, source_type="test_source", title=title)


class CatchAllAdapter(PipeAdapter):
    name = "catch_all"

    def detect(self, raw):
        return True

    def parse(self, raw):
        return self.build_signal(raw, source_type="test_source", title="caught")


class BrokenDetectAdapter(PipeAdapter):
    name = "broken_detect"

    def detect(self, raw):
        raise RuntimeError("boom in detect")


class CrashingParseAdapter(PipeAdapter):
    name = "crashing_parse"

    def parse(self, raw):
        raise KeyError("missing key")


class InvalidOutputAdapter(PipeAdapter):
    """Doğrulamayı atlayarak şemaya uymayan sinyal üretir."""

    name = "invalid_output"

    def parse(self, raw):
        good = super().parse(raw)
        return Signal.model_construct(**{**good.__dict__, "confidence": 5.0})


class NotASignalAdapter(PipeAdapter):
    name = "not_a_signal"

    def parse(self, raw):
        return {"title": "dict instead of Signal"}


class ForeignBindingAdapter(PipeAdapter):
    """Başka bir ham kayda bağlı sinyal döndürür."""

    name = "foreign_binding"

    def parse(self, raw):
        other = RawRecord(source_id=raw.source_id, content="other", received_at=raw.received_at)
        return self.build_signal(other, source_type="test_source", title="wrong record")


class SchemaViolatingAdapter(PipeAdapter):
    """build_signal içinde şema hatası (geçersiz source_type) üretir."""

    name = "schema_violating"

    def parse(self, raw):
        return self.build_signal(raw, source_type="Not A Slug", title="x")


def test_recognized_record_becomes_a_bound_valid_signal():
    record = raw("OK|Disk full on db-1")

    result = normalize(record, [PipeAdapter()])

    assert isinstance(result, Normalized)
    assert result.adapter == "pipe"
    assert result.signal.title == "Disk full on db-1"
    assert result.signal.raw_ref == record.raw_id
    assert result.signal.source_id == record.source_id
    assert result.signal.received_at == record.received_at
    assert result.signal.provenance.adapter == "pipe"
    assert result.signal.provenance.method == "deterministic"


def test_unrecognized_record_is_rejected_not_dropped():
    record = raw("something else")

    result = normalize(record, [PipeAdapter()])

    assert result == Rejected(record.raw_id, "no_adapter", "no adapter recognized the record")


def test_no_adapters_at_all_is_a_rejection():
    assert normalize(raw("OK|x"), []).reason == "no_adapter"


def test_parse_error_carries_the_adapter_reason():
    result = normalize(raw("OK|"), [PipeAdapter()])

    assert isinstance(result, Rejected)
    assert (result.reason, result.detail, result.adapter) == (
        "parse_error",
        "missing title",
        "pipe",
    )


@pytest.mark.parametrize(
    ("adapter", "reason"),
    [
        (BrokenDetectAdapter(), "adapter_error"),
        (CrashingParseAdapter(), "adapter_error"),
        (InvalidOutputAdapter(), "invalid_output"),
        (NotASignalAdapter(), "invalid_output"),
        (ForeignBindingAdapter(), "invalid_output"),
        (SchemaViolatingAdapter(), "invalid_output"),
    ],
)
def test_misbehaving_adapters_never_crash_normalize(adapter, reason):
    record = raw("OK|title")

    result = normalize(record, [adapter])

    assert isinstance(result, Rejected)
    assert result.reason == reason
    assert result.raw_id == record.raw_id
    assert result.adapter == adapter.name
    assert len(result.detail) <= DETAIL_MAX_CHARS


def test_first_matching_adapter_wins():
    record = raw("OK|from pipe")

    assert normalize(record, [PipeAdapter(), CatchAllAdapter()]).adapter == "pipe"
    assert normalize(record, [CatchAllAdapter(), PipeAdapter()]).adapter == "catch_all"


def test_non_matching_adapters_are_skipped():
    result = normalize(raw("anything"), [PipeAdapter(), CatchAllAdapter()])

    assert isinstance(result, Normalized)
    assert result.adapter == "catch_all"


def test_same_record_arriving_later_yields_the_same_signal_id():
    first = normalize(raw("OK|Disk full", received_at=T0), [PipeAdapter()])
    later = normalize(raw("OK|Disk full", received_at=T0 + timedelta(days=1)), [PipeAdapter()])

    assert first.signal.id == later.signal.id


def test_long_detail_is_clipped():
    class LongError(PipeAdapter):
        name = "long_error"

        def parse(self, raw):
            raise ParseError("x" * (DETAIL_MAX_CHARS * 2))

    result = normalize(raw("OK|t"), [LongError()])

    assert len(result.detail) == DETAIL_MAX_CHARS
