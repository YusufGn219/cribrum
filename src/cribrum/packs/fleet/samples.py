"""Filo paketinin örnek sinyalleri (`samples.jsonl`): 15 sentetik kayıt ve beklenen cevapları.

Her satır bir kaydı ve yazarın beklediği kartı ve önceliği taşır; ham kayıt buradan kurulur
(`raw_record`). Beklenen cevaplar yapay zekâ tarafından yazıldı, insan kontrolü yoktur.
Zamanlar 2026-12-01 08:00 (+03:00) anına göre dakika olarak verilir; aynı senaryonun
kayıtları 20 dakikalık gruplama penceresine yakın durur.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.resources import files

from cribrum.core.schema import RawRecord

FORMATS = ("vehicle_telemetry", "depot_report", "support_form")
# Kaynak kimliği: filo paketinin `source_ids` listesiyle aynı.
SOURCE_IDS = {
    "vehicle_telemetry": "synthetic-vehicle_telemetry",
    "depot_report": "synthetic-depot_report",
    "support_form": "synthetic-fleet_support",
}
BASE_TIME = datetime(2026, 12, 1, 8, 0, tzinfo=timezone(timedelta(hours=3)))

_COMMON = {"id", "format", "scenario", "at", "expected_card", "expected_priority"}
_FIELDS = {
    "vehicle_telemetry": {
        "vehicle_id",
        "level",
        "subsystem",
        "event",
        "message",
        "speed_kmh",
        "battery_pct",
        "zone",
    },
    "depot_report": {"report_id", "vehicle_id", "severity", "note", "location"},
    "support_form": {"title", "body"},
}


@dataclass(frozen=True)
class Sample:
    id: int
    format: str
    scenario: str
    at: int
    expected_card: str
    expected_priority: str
    fields: Mapping[str, object]


def load_samples() -> list[Sample]:
    """Paketteki örnekleri okur ve doğrular; bilinmeyen alan ya da biçim hatadır."""
    text = files("cribrum.packs").joinpath("fleet", "samples.jsonl").read_text("utf-8")
    samples, seen = [], set()
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        kind = row.get("format")
        if kind not in FORMATS:
            raise ValueError(f"samples.jsonl:{number}: unknown format {kind!r}")
        unknown = set(row) - _COMMON - _FIELDS[kind]
        if unknown:
            raise ValueError(f"samples.jsonl:{number}: unknown field(s) {sorted(unknown)}")
        if row["id"] in seen:
            raise ValueError(f"samples.jsonl:{number}: duplicate id {row['id']}")
        seen.add(row["id"])
        samples.append(
            Sample(
                id=row["id"],
                format=kind,
                scenario=row["scenario"],
                at=row["at"],
                expected_card=row["expected_card"],
                expected_priority=row["expected_priority"],
                fields={k: v for k, v in row.items() if k not in _COMMON},
            )
        )
    return samples


def raw_record(sample: Sample, received_at: datetime) -> RawRecord:
    """Örnekten, gerçek kaynağın biçiminde ham kayıt kurar."""
    when = (BASE_TIME + timedelta(minutes=sample.at)).isoformat()
    fields = dict(sample.fields)
    if sample.format == "vehicle_telemetry":
        content = json.dumps({"ts": when, **fields}, ensure_ascii=False)
        locator = None
    elif sample.format == "depot_report":
        content = json.dumps({"reported_at": when, **fields}, ensure_ascii=False)
        locator = None
    else:
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("ticket_id", "submitted_at", "channel", "subject", "message"))
        writer.writerow((f"F-{sample.id}", when, "form", fields["title"], fields["body"]))
        content = out.getvalue()
        locator = f"fleet-support.csv:{sample.id + 1}"
    return RawRecord(
        source_id=SOURCE_IDS[sample.format],
        content=content,
        received_at=received_at,
        locator=locator,
    )
