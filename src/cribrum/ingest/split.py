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

Sınırlar (`IngestLimits`, yalnız güvenilmeyen bırakma klasöründen gelen dosya için; işçi
verir, elle `cribrum ingest` vermez ve davranışı değişmez):
- Dosya okunmadan önce boyutu denetlenir; okuma da sınırın bir bayt fazlasında kesilir.
- Kayıt sayısı ve kayıtların toplam metni (CSV'de başlık her kayda eklenir: başlık x satır)
  parçalar üretilmeden önce sınanır; aşan dosya `IngestError` ile reddedilir.
- Dosya bağlantı izlenmeden açılır: sembolik bağlantı, Windows bağlantı noktası (junction,
  reparse point) ve birden çok sabit bağlantılı (hard link) dosya okunmaz; yalnız normal dosya.
Sınırlar kaydı değiştirmez: kabul edilen dosyanın kayıtları ve `raw_id`'leri sınırsız
okumayla aynıdır.
"""

from __future__ import annotations

import csv
import io
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from cribrum.core.schema import RawRecord

MB = 1024 * 1024
# Windows: reparse noktası (sembolik bağlantı, junction, bağlama noktası...).
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class IngestLimits:
    """Güvenilmeyen dosyanın sınırları; `max_text_chars`: kayıtların toplam karakteri."""

    max_bytes: int
    max_records: int
    max_text_chars: int

    def __post_init__(self) -> None:
        if min(self.max_bytes, self.max_records, self.max_text_chars) < 1:
            raise ValueError("ingest limits must be at least 1")


def is_link(info: os.stat_result) -> bool:
    """`lstat` sonucu bir bağlantı mı: sembolik bağlantı ya da (Windows) reparse noktası.

    Python 3.11'de junction için `is_symlink()` `False` döner; öznitelik ona da bakar."""
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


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


def split_file(
    path: Path, source_id: str, received_at: datetime, *, limits: IngestLimits | None = None
) -> list[SourceRecord]:
    """Dosyayı kayıtlara böler; en az bir kayıt döndürür ya da `IngestError` verir.

    `limits` verilirse dosya güvenilmeyen kaynaktan sayılır (modül belgesi)."""
    splitter = _SPLITTERS.get(path.suffix)
    if splitter is None:
        supported = ", ".join(_SPLITTERS)
        raise IngestError(path, f"unsupported file type (supported: {supported})")

    data = _read_bytes(path) if limits is None else _read_untrusted(path, limits.max_bytes)
    text = _decode(path, data)
    del data
    if not text.strip():
        raise IngestError(path, "file is empty")

    pieces = splitter(path, text, limits)
    if limits is not None:
        # JSON ve JSONL parçaları metnin kendisidir (yeni metin kurulmaz); CSV kendisi sınar.
        _check_pieces(path, pieces, limits)
    records = []
    for line, content, locator in pieces:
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


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise IngestError(path, "file not found") from None
    except OSError as exc:
        raise IngestError(path, f"cannot read file: {exc.strerror or type(exc).__name__}") from exc


def _read_untrusted(path: Path, max_bytes: int) -> bytes:
    """Bağlantı izlemeden, yalnız normal ve tek bağlantılı dosyayı, en çok `max_bytes` okur."""
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        raise IngestError(path, "file not found") from None
    except OSError as exc:
        raise IngestError(path, f"cannot read file: {exc.strerror or type(exc).__name__}") from exc
    if is_link(before):
        raise IngestError(path, "file is a link or junction; links are not followed")
    # O_NOFOLLOW (POSIX): son öğe bağlantıysa açılmaz. O_NONBLOCK: adlandırılmış boru
    # (FIFO) açılırken beklemesin; normal dosyanın okunmasını etkilemez.
    flags = os.O_RDONLY
    for name in ("O_BINARY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    try:
        handle = os.open(path, flags)
    except FileNotFoundError:
        raise IngestError(path, "file not found") from None
    except OSError as exc:
        if os.path.islink(path):
            raise IngestError(path, "file is a link or junction; links are not followed") from None
        raise IngestError(path, f"cannot read file: {exc.strerror or type(exc).__name__}") from exc
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise IngestError(path, "not a regular file")
        # Windows'ta `os.open` bağlantı izler: denetim ile açma arasında değiştirilen ad yakalanır.
        known = info.st_ino and before.st_ino  # bazı dosya sistemleri kimlik vermez (0)
        if known and (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
            raise IngestError(path, "file changed while it was opened; not read")
        if info.st_nlink != 1:
            raise IngestError(path, "file has more than one hard link; not read")
        if info.st_size > max_bytes:
            raise IngestError(path, _too_large(info.st_size, max_bytes))
        chunks: list[bytes] = []
        left = max_bytes + 1
        while left > 0:
            chunk = os.read(handle, min(left, MB))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    except OSError as exc:
        raise IngestError(path, f"cannot read file: {exc.strerror or type(exc).__name__}") from exc
    finally:
        os.close(handle)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        # Boyut denetiminden sonra büyüdü.
        raise IngestError(path, _too_large(len(data), max_bytes, at_least=True))
    return data


def _too_large(size: int, limit: int, *, at_least: bool = False) -> str:
    shown = f"at least {_mb(size)}" if at_least else _mb(size)
    return (
        f"file is too large: {shown}, the limit is {_mb(limit)} (setting CRIBRUM_INBOX_MAX_FILE_MB)"
    )


def _mb(size: int) -> str:
    return f"{size / MB:.2f} MB ({size} bytes)"


def _decode(path: Path, data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line = exc.object.count(b"\n", 0, exc.start) + 1
        raise IngestError(path, "file is not valid UTF-8", line) from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _check_pieces(path: Path, pieces: list[_Piece], limits: IngestLimits) -> None:
    _check_count(path, len(pieces), limits)
    _check_text(path, sum(len(content) for _, content, _ in pieces), limits)


def _check_count(path: Path, count: int, limits: IngestLimits) -> None:
    if count > limits.max_records:
        raise IngestError(
            path,
            f"file has more than {limits.max_records} records (setting CRIBRUM_INBOX_MAX_RECORDS)",
        )


def _check_text(path: Path, chars: int, limits: IngestLimits) -> None:
    if chars > limits.max_text_chars:
        raise IngestError(
            path,
            f"records would hold more than {limits.max_text_chars} characters "
            f"({limits.max_text_chars / MB:.2f} MB of text) in total "
            "(a CSV header is repeated in every record; "
            "setting CRIBRUM_INBOX_MAX_TEXT_MB)",
        )


def _split_json(path: Path, text: str, limits: IngestLimits | None) -> list[_Piece]:
    return [(1, text, None)]


def _split_jsonl(path: Path, text: str, limits: IngestLimits | None) -> list[_Piece]:
    return [
        (number, line, None)
        for number, line in enumerate(text.split("\n"), start=1)
        if line.strip()
    ]


def _split_csv(path: Path, text: str, limits: IngestLimits | None) -> list[_Piece]:
    # `StringIO` yalnız "\n" ile böler (`str.splitlines` başka karakterlerde de bölerdi).
    lines = io.StringIO(text).readlines()
    # strict: kapanmamış tırnakla biten (yarım) dosya sessizce tek satır sayılmasın.
    reader = csv.reader(lines, strict=True)
    # Önce yalnız kayıtların bittiği satırlar bulunur; kayıt metni (başlık + satır) sınırlar
    # sınandıktan sonra kurulur: başlık her kayıtta tekrarlandığı için küçük bir dosya çok
    # büyük bir toplam üretebilir.
    ends: list[int] = []
    first = 0
    try:
        if not next(reader):
            raise IngestError(path, "CSV header line is empty", 1)
        first = reader.line_num
        for _ in reader:
            ends.append(reader.line_num)
            if limits is not None:
                _check_count(path, len(ends), limits)
    except csv.Error as exc:
        raise IngestError(path, f"broken CSV: {exc}", (ends[-1] if ends else first) + 1) from None
    if not ends:
        raise IngestError(path, "CSV has a header but no data rows")
    header = "".join(lines[:first])
    if limits is not None:
        body = sum(len(line) for line in lines[first : ends[-1]])
        _check_text(path, len(ends) * len(header) + body, limits)

    pieces: list[_Piece] = []
    start = first
    for end in ends:
        chunk = "".join(lines[start:end])
        pieces.append((start + 1, header + chunk, f"{path.name}:{start + 1}"))
        start = end
    return pieces


_SPLITTERS: dict[str, Callable[[Path, str, IngestLimits | None], list[_Piece]]] = {
    ".json": _split_json,
    ".jsonl": _split_jsonl,
    ".csv": _split_csv,
}
