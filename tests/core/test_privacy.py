"""Kişisel veri kuralları: telefon, kimlik/vergi no, anma ve Markdown kod korunumu."""

import pytest

from cribrum.core.privacy import (
    find_identifiers,
    mask_identifiers,
    mask_markdown,
    tckn_is_valid,
    vkn_is_valid,
)

# Testlerdeki numaralar sahtedir ve `.personal-data-allowlist` dosyasında listelidir.


@pytest.mark.parametrize("value", ["10000000146", "12345678950"])
def test_valid_tckn(value):
    assert tckn_is_valid(value)


@pytest.mark.parametrize(
    "value",
    [
        "10000000147",  # yalnız 11. hane (ikinci kontrol) bozuk
        "10000000157",  # yalnız 10. hane (birinci kontrol) bozuk; ikinci kontrol tutuyor
        "01234567890",
        "1000000014",
        "abcdefghijk",
    ],
)
def test_invalid_tckn(value):
    assert not tckn_is_valid(value)


@pytest.mark.parametrize("value", ["1234567890", "9876543217"])
def test_valid_vkn(value):
    assert vkn_is_valid(value)


@pytest.mark.parametrize("value", ["1234567891", "123456789", "1732612345"])
def test_invalid_vkn(value):
    assert not vkn_is_valid(value)


@pytest.mark.parametrize(
    "text",
    [
        "0532 123 45 67",
        "+90 532 123 45 67",
        "(0532) 123 45 67",
        "5321234567",
        "05321234567",
        "0212 123 45 67",
        "+90 212 123 45 67",
        "(0212) 123 45 67",
    ],
)
def test_phones_are_masked(text):
    assert mask_identifiers(f"Tel: {text}.") == "Tel: [telefon]."


@pytest.mark.parametrize(
    "text",
    [
        "zaman damgası 1732612345",
        "sipariş no 12345678901234",
        "saat 2026-11-20 14:00",
        "hata kodu 504",
        "sabit hat önekiz 2121234567",
    ],
)
def test_non_phone_numbers_are_left_alone(text):
    assert mask_identifiers(text) == text


def test_tckn_with_valid_checksum_is_masked_invalid_is_not():
    assert mask_identifiers("TC: 10000000146") == "TC: [kimlik-no]"
    assert mask_identifiers("No: 10000000147") == "No: 10000000147"


def test_vkn_needs_context_and_checksum():
    assert mask_identifiers("VKN: 1234567890") == "VKN: [vergi-no]"
    assert mask_identifiers("vergi numaram 9876543217") == "vergi numaram [vergi-no]"
    assert mask_identifiers("ürün kodu 1234567890") == "ürün kodu 1234567890"
    assert mask_identifiers("VKN: 1234567891") == "VKN: 1234567891"


def test_findings_do_not_overlap():
    kinds = [f.kind for f in find_identifiers("a@example.com 0532 123 45 67 TC 10000000146")]

    assert kinds == ["email", "phone", "tckn"]


# --- Markdown: kod korunur ---------------------------------------------------


def test_mentions_in_prose_are_masked():
    assert mask_markdown("@destek-ekibi bakar mısınız?") == "[kullanıcı] bakar mısınız?"
    assert mask_markdown("Teşekkürler @ali.") == "Teşekkürler [kullanıcı]."


def test_email_is_not_a_mention():
    assert mask_markdown("yazın: ali@example.com") == "yazın: [email]"


def test_fenced_code_keeps_decorators_but_hides_identifiers():
    text = (
        "Hata alıyorum @ali\n"
        "```python\n"
        "@pytest.fixture\n"
        "@app.route('/fatura')\n"
        'client.login("10000000146", "a@example.com")\n'
        "```\n"
        "Sonra @veli baktı."
    )

    masked = mask_markdown(text)

    assert "@pytest.fixture" in masked
    assert "@app.route('/fatura')" in masked
    assert "10000000146" not in masked and "[kimlik-no]" in masked
    assert "a@example.com" not in masked
    assert masked.startswith("Hata alıyorum [kullanıcı]\n")
    assert masked.endswith("Sonra [kullanıcı] baktı.")


def test_tilde_fence_and_inline_code_are_preserved():
    text = "~~~\n@Override\n~~~\nSatırda `@deprecated` var, @mehmet bakacak."

    masked = mask_markdown(text)

    assert "@Override" in masked
    assert "`@deprecated`" in masked
    assert masked.endswith("[kullanıcı] bakacak.")


def test_unclosed_fence_protects_the_rest():
    masked = mask_markdown("Kod:\n```\n@decorator\nbitmeyen blok")

    assert "@decorator" in masked


def test_decorator_like_text_in_prose_is_kept():
    # Kod işareti olmasa da nokta ya da parantezle devam eden ifade anma sayılmaz.
    assert mask_markdown("@app.route ve @fixture() kullandım") == (
        "@app.route ve @fixture() kullandım"
    )
