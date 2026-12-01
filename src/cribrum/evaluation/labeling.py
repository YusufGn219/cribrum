"""Kör etiketleme dosyaları ve doldurulmuş etiketlerin okunması.

Dosyalarda yalnız issue numarası, maskeli başlık ve metin vardır: model çıktısı, GitHub
etiketi, durum ve bağlantı yoktur. Metnin her satırı alıntı (`> `) olarak yazılır; böylece
metin başlık ya da etiket satırını taklit edemez.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from cribrum.core.entities import fold
from cribrum.core.priority import PRIORITIES
from cribrum.core.runbooks import Runbook
from cribrum.evaluation.records import EvalRecord

NO_CARD = "yok"
SURE = ("evet", "hayir")
COLUMNS = ("issue", "oncelik", "kart", "emin")

# İnsan ve ChatGPT aynı tanımları görür; koddaki öncelik tablosundan bağımsızdır.
DEFINITIONS = {
    "acil": "İş şu an durmuş (fatura kesilemiyor ya da onaylanamıyor, herkesi etkiliyor) ya da "
    "yanlış belge, veri kaybı, güvenlik riski var; beklemez",
    "mudahale": "Bir işlem başarısız ve birinin çözmesi gerekiyor; etkisi sınırlı ya da "
    "dolanılabilir",
    "izle": "Belirti ya da belirsiz şikâyet var, şimdilik eylem gerekmiyor",
    "bilgi": "Arıza yok: kullanım sorusu, istek, duyuru",
}

_BLOCK = re.compile(
    r"^## Kayıt \d+ · issue (\d+)[ \t]*\n"
    r"öncelik:(.*)\nkart:(.*)\nemin:(.*)$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Label:
    issue: int
    priority: str
    card: str
    sure: str


class LabelError(ValueError):
    """Etiket dosyasındaki eksik ya da geçersiz değerler (hepsi birden bildirilir)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


def _quote(record: EvalRecord) -> str:
    text = f"{record.signal.title}\n\n{record.signal.body}".rstrip()
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def _reference(cards: Sequence[Runbook]) -> str:
    lines = ["**Öncelik**", ""]
    lines += [f"- `{level}`: {DEFINITIONS[level]}" for level in reversed(PRIORITIES)]
    lines += ["", f"**Kart** (en uygun tek kart; hiçbiri uymuyorsa `{NO_CARD}`)", ""]
    lines += [f"- `{card.id}` {card.title}: {'; '.join(card.symptoms)}" for card in cards]
    lines += ["", "**Emin:** `evet` ya da `hayir`. Kararsızsan da tahmin yaz."]
    return "\n".join(lines)


def render_for_model(records: Sequence[EvalRecord]) -> str:
    """Dış etiketleyiciye eklenecek dosya: yalnız kayıtlar (tanımlar istemdedir)."""
    parts = [f"# Kayıtlar ({len(records)})"]
    parts += [f"## issue {record.issue}\n\n{_quote(record)}" for record in records]
    return "\n\n".join(parts) + "\n"


def render_for_human(records: Sequence[EvalRecord], cards: Sequence[Runbook]) -> str:
    parts = [
        f"# Elle etiketleme ({len(records)} kayıt)",
        "Her kaydın üç satırını doldur, başka satırı değiştirme. Sırayla git, atlama. "
        "ChatGPT çıktısına bakmadan doldur.",
        _reference(cards),
    ]
    parts += [
        f"## Kayıt {number} · issue {record.issue}\nöncelik: \nkart: \nemin: \n\n{_quote(record)}"
        for number, record in enumerate(records, start=1)
    ]
    return "\n\n".join(parts) + "\n"


def _check(
    rows: Sequence[tuple[int, str, str, str]], expected: Collection[int], cards: Collection[str]
) -> list[Label]:
    known_cards = {fold(card): card for card in (*cards, NO_CARD)}
    known_priorities = {fold(level): level for level in PRIORITIES}
    known_sure = {fold(value): value for value in SURE}
    labels, problems, seen = [], [], set()
    for issue, priority, card, sure in rows:
        if issue not in expected:
            problems.append(f"issue {issue}: not in the sample")
            continue
        if issue in seen:
            problems.append(f"issue {issue}: given twice")
            continue
        seen.add(issue)
        values = []
        for name, raw, known in (
            ("oncelik", priority, known_priorities),
            ("kart", card, known_cards),
            ("emin", sure, known_sure),
        ):
            value = known.get(fold(raw.strip()))
            if value is None:
                shown = raw.strip()[:20] or "empty"
                problems.append(f"issue {issue}: invalid {name} ({shown})")
            values.append(value)
        if None not in values:
            labels.append(Label(issue, *values))
    problems += [f"issue {issue}: missing" for issue in sorted(set(expected) - seen)]
    if problems:
        raise LabelError(problems)
    return sorted(labels, key=lambda label: label.issue)


def read_human(text: str, expected: Collection[int], cards: Collection[str]) -> list[Label]:
    rows = [
        (int(m.group(1)), m.group(2), m.group(3), m.group(4))
        for m in _BLOCK.finditer(text.replace("\r\n", "\n"))
    ]
    return _check(rows, expected, cards)


def read_csv(text: str, expected: Collection[int], cards: Collection[str]) -> list[Label]:
    """ChatGPT'nin CSV'si ya da depodaki etiket dosyası; kod çiti satırları yok sayılır."""
    lines = [
        line
        for line in text.lstrip("﻿").splitlines()
        if line.strip() and not line.strip().startswith("```")
    ]
    reader = csv.reader(lines, skipinitialspace=True)
    header = next(reader, None)
    if header is None or tuple(fold(cell) for cell in header) != tuple(map(fold, COLUMNS)):
        raise LabelError([f"first line must be: {','.join(COLUMNS)}"])
    rows = []
    for row in reader:
        if len(row) != len(COLUMNS) or not row[0].strip().isdigit():
            raise LabelError([f"bad row near line {reader.line_num}: expected 4 fields"])
        rows.append((int(row[0]), row[1], row[2], row[3]))
    return _check(rows, expected, cards)


def to_csv(labels: Sequence[Label]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    writer.writerows((x.issue, x.priority, x.card, x.sure) for x in labels)
    return out.getvalue()


def write_new(path: Path, text: str) -> bool:
    """Var olan dosyanın üzerine yazmaz. Aynı içerik varsa `False`, farklıysa hata."""
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            return False
        raise FileExistsError(f"{path} exists with different content; not overwritten")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return True
