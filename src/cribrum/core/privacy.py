"""Kişisel veri: bulma ve maskeleme.

Aynı kurallar iki yerde kullanılır:
- adaptörler sinyal metnini maskeler,
- commit öncesi kontrol (`cribrum.checks.personal_data`) depoya girecek dosyaları tarar.

Bulunanlar:
- e-posta,
- Türkiye telefon numarası (cep: 5xx ile başlar; sabit hat 0 ya da +90 ister),
- TC kimlik no (11 hane, kontrol haneleri tutmalı),
- vergi no (10 hane, kontrol hanesi tutmalı ve yakınında "vkn/vergi" geçmeli; kontrol hanesi
  tek başına zayıf olduğu için bağlam şartı var),
- `@kullanıcıadı` anmaları (yalnız Markdown'da, kod dışında).

Markdown'da (GitHub issue) kod blokları ve satır içi kod korunur: `@pytest.fixture` gibi
ifadeler bozulmaz; yalnız kimlik bilgileri (e-posta, telefon, kimlik/vergi no) maskelenir.
Satır içi kod aralıkları doğrusal sürede bulunur (`_inline_code_spans`); uzun ters tırnak
dizileri maskeleyiciyi takamaz.

Sıra: önce görünmez karakterler atılır (`strip_invisible`), sonra maskelenir. Tersi olursa
yumuşak tire ya da sıfır genişlikli boşlukla bölünmüş numara maskeden kaçar ve metin sonradan
temizlenince okunur hale gelir. Maskeleme işlevleri bunu kendileri yapmaz (`find_identifiers`
konum döndürür); çağıran sırayı korur.

Bilinen sınırlar: metin içindeki kişi adları bulunamaz; kod işareti olmadan düz metne
yapıştırılmış kodda `@ifade` anma sanılabilir (nokta ya da parantezle devam edenler hariç).
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass

EMAIL_MASK = "[email]"
PHONE_MASK = "[telefon]"
TCKN_MASK = "[kimlik-no]"
VKN_MASK = "[vergi-no]"
MENTION_MASK = "[kullanıcı]"

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Cep: 0532 123 45 67, +90 532 123 45 67, (0532) 123 45 67, 5321234567.
# Sabit hat: 0212 123 45 67, +90 212 123 45 67 (0 ya da +90 şart).
# 10 haneli Unix zaman damgası (1732612345), uzun sipariş no ve tarih-saat eşleşmez.
PHONE = re.compile(
    r"(?<!\d)(?:"
    r"\(?(?:\+90[\s-]?|0)?\(?5\d{2}\)?"
    r"|(?:\+90[\s-]?\(?0?|\(?0)[2-4]\d{2}\)?"
    r")[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)"
)
_TCKN_CANDIDATE = re.compile(r"(?<!\d)[1-9]\d{10}(?!\d)")
_VKN_CANDIDATE = re.compile(r"(?<!\d)\d{10}(?!\d)")
_VKN_CONTEXT = re.compile(r"(?i)(vkn|vergi|tax)")
_VKN_CONTEXT_CHARS = 30
# GitHub kullanıcı adı: harf-rakam ve tek tire, en çok 39 karakter.
# E-posta içindeki @ (önünde harf var) ve "@app.route", "@fixture(" gibi devamlar anma sayılmaz.
MENTION = re.compile(
    r"(?<![\w@./])@[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}(?![\w-])(?!\.\w|\()"
)
_FENCED_CODE = re.compile(
    r"^[ ]{0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^[ ]{0,3}\1[ \t]*$|\Z)", re.MULTILINE | re.DOTALL
)
_BACKTICKS = re.compile(r"`+")


def strip_invisible(text: str) -> str:
    """Maskelemeden önce: görünmez karakterler atılır.

    Atılan: biçim karakterleri (yumuşak tire, sıfır genişlikli boşluk ve birleştirici, BOM,
    yön işaretleri), boşluk olmayan denetim karakterleri, surrogate, özel kullanım ve
    atanmamış karakterler. Boşluk sayılan denetim karakterleri (satır sonu, sekme) kalır.
    """
    return "".join(
        char for char in text if char.isspace() or not unicodedata.category(char).startswith("C")
    )


def tckn_is_valid(value: str) -> bool:
    if len(value) != 11 or not value.isdigit() or value[0] == "0":
        return False
    d = [int(c) for c in value]
    if (sum(d[0:9:2]) * 7 - sum(d[1:8:2])) % 10 != d[9]:
        return False
    return sum(d[:10]) % 10 == d[10]


def vkn_is_valid(value: str) -> bool:
    if len(value) != 10 or not value.isdigit():
        return False
    d = [int(c) for c in value]
    total = 0
    for i in range(9):
        step = (d[i] + 9 - i) % 10
        weighted = (step * 2 ** (9 - i)) % 9
        if step != 0 and weighted == 0:
            weighted = 9
        total += weighted
    return (10 - total % 10) % 10 == d[9]


@dataclass(frozen=True)
class Finding:
    kind: str  # email, phone, tckn, vkn, mention
    start: int
    end: int
    value: str


def find_identifiers(text: str) -> list[Finding]:
    """E-posta, telefon, TC kimlik no ve vergi no bulguları (çakışmasız, sıralı)."""
    found: list[Finding] = []

    def taken(start: int, end: int) -> bool:
        return any(f.start < end and start < f.end for f in found)

    for m in EMAIL.finditer(text):
        found.append(Finding("email", m.start(), m.end(), m.group()))
    for m in PHONE.finditer(text):
        if not taken(m.start(), m.end()):
            found.append(Finding("phone", m.start(), m.end(), m.group()))
    for m in _TCKN_CANDIDATE.finditer(text):
        if tckn_is_valid(m.group()) and not taken(m.start(), m.end()):
            found.append(Finding("tckn", m.start(), m.end(), m.group()))
    for m in _VKN_CANDIDATE.finditer(text):
        context = text[max(0, m.start() - _VKN_CONTEXT_CHARS) : m.start()]
        if (
            vkn_is_valid(m.group())
            and _VKN_CONTEXT.search(context)
            and not taken(m.start(), m.end())
        ):
            found.append(Finding("vkn", m.start(), m.end(), m.group()))
    return sorted(found, key=lambda f: f.start)


def find_mentions(text: str) -> list[Finding]:
    return [Finding("mention", m.start(), m.end(), m.group()) for m in MENTION.finditer(text)]


_MASKS = {
    "email": EMAIL_MASK,
    "phone": PHONE_MASK,
    "tckn": TCKN_MASK,
    "vkn": VKN_MASK,
    "mention": MENTION_MASK,
}


def _apply(text: str, findings: list[Finding]) -> str:
    out, cursor = [], 0
    for f in sorted(findings, key=lambda f: f.start):
        out.append(text[cursor : f.start])
        out.append(_MASKS[f.kind])
        cursor = f.end
    out.append(text[cursor:])
    return "".join(out)


def mask_identifiers(text: str) -> str:
    """Düz metin için: e-posta, telefon, TC kimlik no ve vergi no maskelenir."""
    return _apply(text, find_identifiers(text))


def _mask_prose(text: str) -> str:
    masked = mask_identifiers(text)
    return _apply(masked, find_mentions(masked))


def _inline_code_spans(text: str) -> list[tuple[int, int]]:
    """Satır içi kod aralıkları `(başlangıç, bitiş)`.

    Önceki düzenli ifadeyle (`(`+)(?!`).+?(?<!`)\\1(?!`)`, DOTALL) aynı aralıklar, ama
    O(n log n) sürede (ifade ters tırnak dizisinde ikinci dereceden süre alıyordu):
    - Açılış, bir ters tırnak dizisinin sonekidir; en soldaki başlangıç (en uzun sonek) önce
      denenir.
    - Kapanış, açılıştan sonraki, uzunluğu tam açılışınki kadar olan ilk dizidir.
    - Kapanış yoksa bir kısa sonek, o da yoksa sonraki dizi denenir; eşleşmeden sonra arama
      kapanıştan sonra sürer.
    """
    runs = [(m.start(), m.end()) for m in _BACKTICKS.finditer(text)]
    by_length: dict[int, list[int]] = {}
    for index, (start, end) in enumerate(runs):
        by_length.setdefault(end - start, []).append(index)
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(runs):
        start, end = runs[index]
        for length in range(end - start, 0, -1):
            same = by_length.get(length, ())
            position = bisect_right(same, index)
            if position < len(same):
                close = same[position]
                spans.append((end - length, runs[close][1]))
                index = close + 1
                break
        else:
            index += 1
    return spans


def _split_inline(text: str) -> list[tuple[bool, str]]:
    parts, cursor = [], 0
    for start, end in _inline_code_spans(text):
        parts.append((False, text[cursor:start]))
        parts.append((True, text[start:end]))
        cursor = end
    parts.append((False, text[cursor:]))
    return parts


def mask_markdown(text: str) -> str:
    """Markdown için: kod blokları ve satır içi kodda yalnız kimlik bilgileri maskelenir;
    kod dışındaki metinde ayrıca `@kullanıcıadı` anmaları maskelenir."""
    out, cursor = [], 0
    for m in _FENCED_CODE.finditer(text):
        out.extend(_mask_text_with_inline(text[cursor : m.start()]))
        out.append(mask_identifiers(m.group()))
        cursor = m.end()
    out.extend(_mask_text_with_inline(text[cursor:]))
    return "".join(out)


def _mask_text_with_inline(text: str) -> list[str]:
    return [
        mask_identifiers(part) if is_code else _mask_prose(part)
        for is_code, part in _split_inline(text)
    ]
