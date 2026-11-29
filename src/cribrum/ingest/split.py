"""Girdi dosyasını ham kayıtlara böler.

Bölme kuralları `raw_id`'yi belirler; değişirse aynı veri yeniden yüklenince çoğalır.
- `.json`: dosyanın tamamı bir kayıt, konumsuz.
- `.jsonl`: her dolu satır bir kayıt, konumsuz.
- `.csv`: başlık satırı + tek veri satırı bir kayıt (tırnak içindeki çok satırlı mesajlar
  korunur); konum `dosya:satır_no`.

Metin okuma:
- UTF-8; baştaki BOM kodlama işaretidir, içeriğe (ve kimliğe) girmez.
- `\\r\\n` ve `\\r` satır sonları `\\n` olur.
- Satır yalnız `\\n` ile biter. U+2028 gibi karakterler JSON metninin içinde ham
  durabilir; kaydı bölmez.

Okunamayan dosya sessizce geçmez: `IngestError` verilir. Hata metnine kayıt içeriği konmaz.
Yarım JSON gibi satır düzeyindeki bozukluklar burada ayıklanmaz; kayıt olur ve
normalizasyonda karantinaya gider.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from cribrum.core.schema import RawRecord


class IngestError(Exception):
    """Dosya yüklenemedi; `line` biliniyorsa sorunun başladığı satırdır."""

    def __init__(self, path: Path, reason: str, line: int | None = None) -> None:
        self.path = path
        self.reason = reason
        self.line = line
        where = path.as_posix() if line is None else f"{path.as_posix()}:{line}"
        super().__init__(f"{where}: {reason}")


@dataclass(frozen=True)
class SourceRecord:
    # Kaydın dosyada başladığı satır: yalnız mesajlar içindir, kimliğe girmez.
    line: int
    record: RawRecord


# (satır, içerik, konum)
_Piece = tuple[int, str, str | None]


def split_file(path: Path, source_id: str, received_at: datetime) -> list[SourceRecord]:
    """Dosyayı kayıtlara böler; en az bir kayıt döndürür ya da `IngestError` verir."""
    splitter = _SPLITTERS.get(path.suffix)
    if splitter is None:
        supported = ", ".join(_SPLITTERS)
        raise IngestError(path, f"unsupported file type (supported: {supported})")

    text = _read_text(path)
    if not text.strip():
        raise IngestError(path, "file is empty")

    records = []
    for line, content, locator in splitter(path, text):
        try:
            record = RawRecord(
                source_id=source_id, content=content, received_at=received_at, locator=locator
            )
        except ValidationError as exc:
            # pydantic'in metni girdiyi tekrarlar; yalnız alan adları yazılır.
            fields = ", ".join(sorted({str(error["loc"][0]) for error in exc.errors()}))
            raise IngestError(path, f"invalid record field(s): {fields}", line) from None
        records.append(SourceRecord(line=line, record=record))
    return records


def records_from_file(path: Path, source_id: str, received_at: datetime) -> list[RawRecord]:
    return [item.record for item in split_file(path, source_id, received_at)]


def _read_text(path: Path) -> str:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise IngestError(path, "file not found") from None
    except OSError as exc:
        raise IngestError(path, f"cannot read file: {exc.strerror or type(exc).__name__}") from exc
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line = exc.object.count(b"\n", 0, exc.start) + 1
        raise IngestError(path, "file is not valid UTF-8", line) from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _split_json(path: Path, text: str) -> list[_Piece]:
    return [(1, text, None)]


def _split_jsonl(path: Path, text: str) -> list[_Piece]:
    return [
        (number, line, None)
        for number, line in enumerate(text.split("\n"), start=1)
        if line.strip()
    ]


def _split_csv(path: Path, text: str) -> list[_Piece]:
    # `StringIO` yalnız "\n" ile böler (`str.splitlines` başka karakterlerde de bölerdi).
    lines = io.StringIO(text).readlines()
    # strict: kapanmamış tırnakla biten (yarım) dosya sessizce tek satır sayılmasın.
    reader = csv.reader(lines, strict=True)
    pieces: list[_Piece] = []
    start = 0
    try:
        if not next(reader):
            raise IngestError(path, "CSV header line is empty", 1)
        start = reader.line_num
        header = "".join(lines[:start])
        for _ in reader:
            chunk = "".join(lines[start : reader.line_num])
            pieces.append((start + 1, header + chunk, f"{path.name}:{start + 1}"))
            start = reader.line_num
    except csv.Error as exc:
        raise IngestError(path, f"broken CSV: {exc}", start + 1) from None
    if not pieces:
        raise IngestError(path, "CSV has a header but no data rows")
    return pieces


_SPLITTERS: dict[str, Callable[[Path, str], list[_Piece]]] = {
    ".json": _split_json,
    ".jsonl": _split_jsonl,
    ".csv": _split_csv,
}
