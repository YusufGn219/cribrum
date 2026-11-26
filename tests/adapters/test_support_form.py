"""Destek formu adaptörü: kişisel veri taşınmaz, metindeki e-posta/telefon maskelenir."""

from datetime import UTC, datetime, timedelta

import pytest

from cribrum.adapters import SupportFormAdapter
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import BODY_MAX_CHARS, RawRecord

T0 = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
HEADER = "ticket_id,submitted_at,channel,customer_name,email,area,subject,message\n"


def run(entities, content, *, received_at=T0, locator="forms.csv:2"):
    raw = RawRecord(source_id="forms-a", content=content, received_at=received_at, locator=locator)
    return normalize(raw, [SupportFormAdapter(entities)])


def row(
    *,
    ticket="T-1",
    submitted="2026-11-20T14:05:00+03:00",
    subject="Ödeme yapamıyorum",
    message="Kart hata veriyor",
    area="",
):
    return (
        HEADER
        + f'{ticket},{submitted},form,Ali Veli,ali@example.com,{area},{subject},"{message}"\n'
    )


@pytest.fixture
def fixture_signals(entities, all_fixture_records):
    results = [
        normalize(r, [SupportFormAdapter(entities)]) for r in all_fixture_records["support_form"]
    ]
    assert all(isinstance(r, Normalized) for r in results)
    return [r.signal for r in results]


def test_fixture_rows_become_one_signal_each(fixture_signals):
    assert [s.attributes["ticket_id"] for s in fixture_signals] == [
        "T-1001",
        "T-1002",
        "T-1003",
        "T-1004",
    ]
    assert all(s.kind == "complaint" for s in fixture_signals)


def test_personal_columns_never_reach_the_signal(fixture_signals):
    dumped = fixture_signals[0].model_dump_json()

    for secret in ("Ayşe Yılmaz", "ayse@example.com", "0532 123 45 67", "customer_name"):
        assert secret not in dumped
    assert set(fixture_signals[0].attributes) == {"ticket_id", "channel", "area"}


def test_emails_and_phones_in_message_are_masked(fixture_signals):
    body = fixture_signals[0].body

    assert "[email]" in body and "[telefon]" in body


def test_order_numbers_and_dates_are_not_masked_and_multiline_message_survives(fixture_signals):
    body = fixture_signals[1].body

    assert "12345678901234" in body
    assert "2026-11-20 14:00" in body
    assert "\n" in body


@pytest.mark.parametrize(
    ("index", "entity"),
    [
        (0, "payment"),  # area sütunu: "Ödeme"
        (1, "auth"),  # metin: "Giriş sorunu", "oturum"
        (2, "unknown"),  # takma ad yok
        (3, "unknown"),  # ödeme + giriş: belirsiz
    ],
)
def test_entity_resolution(fixture_signals, index, entity):
    assert fixture_signals[index].entity == entity


def test_title_falls_back_to_message_when_subject_is_empty(fixture_signals):
    assert fixture_signals[3].title == "Ödemede sorun var ve giriş de yapamıyorum."


def test_times_become_utc_and_ticket_is_the_dedup_key(fixture_signals):
    s = fixture_signals[0]

    assert s.occurred_at == datetime(2026, 11, 20, 11, 5, tzinfo=UTC)
    assert s.dedup_key == "synthetic-support_form:T-1001"


def test_row_without_ticket_has_no_dedup_key(entities):
    assert run(entities, row(ticket="")).signal.dedup_key is None


def test_naive_submitted_at_is_a_parse_error(entities):
    result = run(entities, row(submitted="2026-11-20T14:05:00"))

    assert result.reason == "parse_error"
    assert "without timezone" in result.detail


def test_empty_subject_and_message_is_a_parse_error(entities):
    assert run(entities, row(subject="", message="")).reason == "parse_error"


def test_row_with_wrong_field_count_is_a_parse_error(entities):
    assert run(entities, HEADER + "T-1,2026-11-20T14:05:00+03:00,form\n").reason == "parse_error"


def test_header_without_required_columns_is_not_recognized(entities):
    content = "ticket_id,subject\nT-1,Merhaba\n"

    assert run(entities, content).reason == "no_adapter"


@pytest.mark.parametrize("content", ["", "  \n", HEADER, HEADER + row()[len(HEADER) :] * 2])
def test_empty_header_only_or_multi_row_input_is_rejected(entities, content):
    assert isinstance(run(entities, content), Rejected)


def test_turkish_and_long_message(entities):
    long_message = "Şikâyetim: ğüşıöç İĞÜŞÖÇ " + "a" * BODY_MAX_CHARS

    s = run(entities, row(message=long_message)).signal

    assert s.body.startswith("Şikâyetim: ğüşıöç İĞÜŞÖÇ")
    assert len(s.body) == BODY_MAX_CHARS
    assert s.truncated is True


def test_same_row_later_keeps_id_and_identical_rows_elsewhere_stay_separate(entities):
    first = run(entities, row(ticket=""))
    later = run(entities, row(ticket=""), received_at=T0 + timedelta(days=1))
    other_line = run(entities, row(ticket=""), locator="forms.csv:3")

    assert first.signal.id == later.signal.id
    assert first.signal.id != other_line.signal.id
