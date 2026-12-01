"""Ham issue dosyasından ölçüm örneklemi: sistemin gördüğü (maskeli) sinyaller."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cribrum.adapters import default_adapters
from cribrum.core.adapter import Rejected, normalize
from cribrum.ingest import split_file
from cribrum.store import IncidentSignal

SOURCE_ID = "github:furkankadioglu/efatura"
SAMPLE_SIZE = 50
HUMAN_SIZE = 20
SEED = 20261201


@dataclass(frozen=True)
class EvalRecord:
    issue: int
    signal: IncidentSignal


def load_records(path: Path) -> list[EvalRecord]:
    """Dosyadaki bütün issue'lar; adaptörün reddettiği kayıt hatadır (sessizce elenmez)."""
    adapters = default_adapters()
    records = []
    for item in split_file(path, SOURCE_ID, datetime.now(UTC)):
        result = normalize(item.record, adapters)
        if isinstance(result, Rejected):
            raise ValueError(f"line {item.line}: record rejected ({result.reason})")
        signal = result.signal
        records.append(
            EvalRecord(
                issue=json.loads(item.record.content)["number"],
                signal=IncidentSignal(
                    id=signal.id,
                    source_id=signal.source_id,
                    source_type=signal.source_type,
                    kind=signal.kind,
                    entity=signal.entity,
                    time=signal.occurred_at or signal.received_at,
                    title=signal.title,
                    body=signal.body,
                ),
            )
        )
    issues = [record.issue for record in records]
    if len(set(issues)) != len(issues):
        raise ValueError("the file holds the same issue number twice")
    return records


def sample(
    records: list[EvalRecord], size: int = SAMPLE_SIZE, human: int = HUMAN_SIZE, seed: int = SEED
) -> tuple[list[EvalRecord], list[EvalRecord]]:
    """(örneklem, insanın etiketleyeceği alt küme). Dosya sırasına bağlı değildir."""
    if not 0 < human <= size <= len(records):
        raise ValueError(f"need 0 < human <= size <= {len(records)} records")
    chooser = random.Random(seed)
    chosen = chooser.sample(sorted(records, key=lambda r: r.issue), size)
    return chosen, chooser.sample(chosen, human)
