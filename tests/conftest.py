"""Ortak test yardımcıları: sentetik örnek dosyaları alımın bölücüsüyle ham kayıtlara çevirir."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from cribrum.core.entities import EntityMap
from cribrum.core.schema import RawRecord
from cribrum.ingest import records_from_file
from db_support import db, db_url, empty_db  # noqa: F401  (veritabanı fixture'ları)

FIXTURES = Path(__file__).parent / "fixtures"
RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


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
            for record in records_from_file(file, f"synthetic-{folder.name}", RECEIVED)
        ]
    return result
