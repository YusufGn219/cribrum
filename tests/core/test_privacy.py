"""Kişisel veri kuralları: telefon, kimlik/vergi no, anma, Markdown kod korunumu, görünmez
karakterler ve maskeleyicinin süresi."""

import random
import re
import time

import pytest

from cribrum.core.privacy import (
    _inline_code_spans,
    find_identifiers,
    mask_identifiers,
    mask_markdown,
    strip_invisible,
    tckn_is_valid,
    vkn_is_valid,
)
from cribrum.triage.prompt import clean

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


# --- Görünmez karakterler: önce temizlenir, sonra maskelenir ------------------

# Yumuşak tire, sıfır genişlikli boşluk, kelime birleştirici, BOM, NUL ve ESC.
INVISIBLE = ["­", "​", "⁠", "﻿", "\x00", "\x1b"]
HIDDEN = [
    ("Tel 0532{}123 45 67 arayın", "Tel [telefon] arayın", "123 45 67"),
    ("Tel 05{}32 123 45 67 arayın", "Tel [telefon] arayın", "123 45 67"),
    ("Yazan ali{}@example.com bekliyor", "Yazan [email] bekliyor", "ali"),
    ("TC 100000{}00146 burada", "TC [kimlik-no] burada", "00146"),
    ("vergi no 1234{}567890 burada", "vergi no [vergi-no] burada", "567890"),
]


def test_strip_invisible_keeps_line_breaks_and_tabs():
    assert strip_invisible("a­b​c\x00d\x1b[31m\te\r\nf\ud800gh") == "abcd[31m\te\r\nfgh"


@pytest.mark.parametrize("char", INVISIBLE)
@pytest.mark.parametrize(("template", "expected", "secret"), HIDDEN)
def test_identifier_split_by_an_invisible_character_is_masked(char, template, expected, secret):
    text = template.format(char)

    for masked in (mask_identifiers(strip_invisible(text)), mask_markdown(strip_invisible(text))):
        assert masked == expected
        # Sonradan temizlense de okunur hale gelmez.
        assert secret not in clean(masked)


@pytest.mark.parametrize(("template", "expected", "secret"), HIDDEN)
def test_masking_before_cleaning_would_leak(template, expected, secret):
    """Sıranın neden önemli olduğu: maske önce uygulanırsa temizlik numarayı açar."""
    assert secret in clean(mask_identifiers(template.format("­")))


# --- Satır içi kod: doğrusal süre, eski ifadeyle aynı aralıklar ----------------

_OLD_INLINE_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)


@pytest.mark.parametrize(
    "text",
    [
        "`a`",
        "``a`",
        "``a``b`c`",
        "` a ``b`` c `",
        "```",
        "`\n`",
        "a `` ` `` b",
        "``x`y``",
        "`@ali` ve `` `@veli` `` ve @can",
    ],
)
def test_inline_code_spans_match_the_old_pattern(text):
    assert _inline_code_spans(text) == [m.span() for m in _OLD_INLINE_CODE.finditer(text)]


def test_inline_code_spans_match_the_old_pattern_on_random_text():
    rng = random.Random(20261201)
    for _ in range(3000):
        text = "".join(rng.choice("``` a@\n") for _ in range(rng.randint(0, 40)))
        assert _inline_code_spans(text) == [m.span() for m in _OLD_INLINE_CODE.finditer(text)]


def test_long_backtick_run_does_not_stall_the_masker():
    # Eski ifade bu girdide ikinci dereceden süre alıyordu (n=20 000'de ~20 sn). Sınır
    # cömerttir: doğrusal yol milisaniyeler sürer. Dizi satır başında değil (kod bloğu
    # açılışı sayılmasın) ve ardından e-posta karakteri gelmiyor: ölçülen yalnız satır içi kod.
    n = 20_000
    text = "x " + "`" * n + "!" * n + " @veli"
    started = time.perf_counter()
    masked = mask_markdown(text)
    assert time.perf_counter() - started < 1.0
    assert masked.endswith(" [kullanıcı]")
