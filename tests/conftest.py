"""Ortak test yardımcıları: sentetik örnek dosyaları ham kayıtlara böler.

Bölme kuralları iş 1.5'teki alımın (ingest) yapacağının küçük bir taslağıdır:
- `.json`: dosyanın tamamı bir kayıt.
- `.jsonl`: her dolu satır bir kayıt.
- `.csv`: başlık satırı + her veri satırı bir kayıt (tırnak içindeki çok satırlı mesajlar
  korunur); konum `dosya:satır_no`.
"""

import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cribrum.core.entities import EntityMap
from cribrum.core.schema import RawRecord

FIXTURES = Path(__file__).parent / "fixtures"
RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


def records_from_file(path: Path, source_id: str) -> list[RawRecord]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return [RawRecord(source_id=source_id, content=text, received_at=RECEIVED)]
    if path.suffix == ".jsonl":
        return [
            RawRecord(source_id=source_id, content=line, received_at=RECEIVED)
            for line in text.splitlines()
            if line.strip()
        ]
    if path.suffix == ".csv":
        return _csv_records(path, text, source_id)
    raise ValueError(f"unsupported fixture: {path}")


def _csv_records(path: Path, text: str, source_id: str) -> list[RawRecord]:
    lines = text.splitlines(keepends=True)
    reader = csv.reader(lines)
    next(reader)
    header = "".join(lines[: reader.line_num])
    records = []
    start = reader.line_num
    for _ in reader:
        chunk = "".join(lines[start : reader.line_num])
        records.append(
            RawRecord(
                source_id=source_id,
                content=header + chunk,
                received_at=RECEIVED,
                locator=f"{path.name}:{start + 1}",
            )
        )
        start = reader.line_num
    return records


@pytest.fixture(scope="session")
def entities() -> EntityMap:
    return EntityMap.load()


@pytest.fixture(scope="session")
def all_fixture_records() -> dict[str, list[RawRecord]]:
    """Kaynak türüne göre tüm sentetik örnek kayıtlar."""
    result: dict[str, list[RawRecord]] = {}
    for folder in sorted(p for p in FIXTURES.iterdir() if p.is_dir()):
        result[folder.name] = [
            record
            for file in sorted(folder.iterdir())
            for record in records_from_file(file, f"synthetic-{folder.name}")
        ]
    return result
