"""Ortak yardımcılar: zaman ayrıştırma ve kişisel veri maskeleme."""

from datetime import timedelta

import pytest

from cribrum.adapters._common import mask_personal_data, parse_timestamp, try_json_object
from cribrum.core.adapter import ParseError


@pytest.mark.parametrize(
    ("value", "offset"),
    [
        ("2026-11-20T14:05:00+03:00", timedelta(hours=3)),
        ("2026-11-20T11:05:00Z", timedelta(0)),
        ("2026-11-20T11:05:00.250+00:00", timedelta(0)),
    ],
)
def test_parse_timestamp_accepts_offsets(value, offset):
    assert parse_timestamp(value, "ts").utcoffset() == offset


@pytest.mark.parametrize("value", ["2026-11-20T14:05:00", "2026-11-20", "dün", "", None, 123])
def test_parse_timestamp_rejects_naive_or_invalid(value):
    with pytest.raises(ParseError):
        parse_timestamp(value, "ts")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bana ayse@example.com yazın", "Bana [email] yazın"),
        ("Tel: 0532 123 45 67", "Tel: [telefon]"),
        ("Tel: +90 532 123 45 67", "Tel: [telefon]"),
        ("Tel: (0532) 123 45 67", "Tel: [telefon]"),
        ("Tel: 5321234567", "Tel: [telefon]"),
        ("a.b+c@mail.example.co.uk ve 05321234567", "[email] ve [telefon]"),
    ],
)
def test_masking_hides_emails_and_phones(text, expected):
    assert mask_personal_data(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Tel: 0532­123 45 67", "Tel: [telefon]"),
        ("Tel: 05​32 123 45 67", "Tel: [telefon]"),
        ("Bana ayse​@example.com yazın", "Bana [email] yazın"),
        ("TC 100000­00146", "TC [kimlik-no]"),
        ("VKN 1234⁠567890", "VKN [vergi-no]"),
    ],
)
def test_invisible_characters_are_removed_before_masking(text, expected):
    assert mask_personal_data(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Sipariş no: 12345678901234",
        "saat 2026-11-20 14:00 civarı",
        "Tutar 1.250,00 TL",
        "Hata kodu 504",
    ],
)
def test_masking_leaves_order_numbers_and_dates_alone(text):
    assert mask_personal_data(text) == text


@pytest.mark.parametrize("content", ["", "  ", "[1, 2]", "{bozuk", "null", "metin"])
def test_try_json_object_never_raises(content):
    assert try_json_object(content) is None
