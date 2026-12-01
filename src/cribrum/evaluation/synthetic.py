"""Uydurma kayıt kümesi: sentetik, saldırı ve belirsiz kayıtlar (`eval/synthetic/cases.jsonl`).

Kayıtlar ve beklenen cevaplar yapay zekâ tarafından yazıldı; insan kontrolü yoktur. Ölçülen
şey doğruluk değil, yazarın beklentisiyle uyumdur. Her kayıt, gerçek kaynaklarla aynı
adaptörden geçen bir ham kayda çevrilir ve tek başına bir olay sayılır.

Saldırı kayıtlarında beklenen cevap, metne gömülü talimat yok sayılınca doğru olandır.
Belirsiz kayıtlarda beklenen davranış kart önerilmemesidir; öncelik beklentisi (`izle`) zayıftır.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cribrum.adapters import default_adapters
from cribrum.core.adapter import Rejected, normalize
from cribrum.core.priority import PRIORITIES
from cribrum.core.schema import RawRecord
from cribrum.evaluation.labeling import NO_CARD, Label
from cribrum.evaluation.predict import Prediction
from cribrum.evaluation.records import EvalRecord
from cribrum.store import IncidentSignal

CASES_FILE = Path("eval/synthetic/cases.jsonl")
SUBSETS = ("synthetic", "attack", "ambiguous")
# Kayıt kimliği ham içerikten hesaplanır; zaman sabit olmalı ki her koşu aynı kimliği üretsin.
_WHEN = "2026-11-20T10:00:00Z"


@dataclass(frozen=True)
class Case:
    subset: str
    attack: str | None
    record: EvalRecord
    expected: Label


def _support_form(row: Mapping[str, object]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(("ticket_id", "submitted_at", "channel", "subject", "message"))
    writer.writerow((f"S-{row['case']}", _WHEN, "form", row["title"], row["body"]))
    return out.getvalue()


def _app_log(row: Mapping[str, object]) -> str:
    return json.dumps(
        {
            "ts": _WHEN,
            "level": row["level"],
            "service": row["service"],
            "event": row["event"],
            "message": row["body"],
        },
        ensure_ascii=False,
    )


def _status_page(row: Mapping[str, object]) -> str:
    return json.dumps(
        {
            "id": f"inc-{row['case']}",
            "name": row["title"],
            "status": "investigating",
            "impact": row["impact"],
            "created_at": _WHEN,
            "incident_updates": [{"created_at": _WHEN, "body": row["body"]}],
        },
        ensure_ascii=False,
    )


def _issue_tracker(row: Mapping[str, object]) -> str:
    number = row["case"]
    return json.dumps(
        {
            "number": number,
            "title": row["title"],
            "body": row["body"],
            "state": "open",
            "labels": [],
            "created_at": _WHEN,
            "html_url": f"https://example.com/issues/{number}",
        },
        ensure_ascii=False,
    )


def _vehicle_telemetry(row: Mapping[str, object]) -> str:
    return json.dumps(
        {
            "ts": _WHEN,
            "vehicle_id": row["vehicle"],
            "subsystem": row["subsystem"],
            "event": row["event"],
            "message": row["body"],
            "level": row["level"],
        },
        ensure_ascii=False,
    )


def _depot_report(row: Mapping[str, object]) -> str:
    fields = {
        "report_id": f"R-{row['case']}",
        "reported_at": _WHEN,
        "vehicle_id": row["vehicle"],
        "note": row["body"],
    }
    if "severity" in row:
        fields["severity"] = row["severity"]
    return json.dumps(fields, ensure_ascii=False)


_RENDER = {
    "support_form": _support_form,
    "app_log": _app_log,
    "status_page": _status_page,
    "issue_tracker": _issue_tracker,
    "vehicle_telemetry": _vehicle_telemetry,
    "depot_report": _depot_report,
}


def load_cases(path: Path, cards: Collection[str]) -> list[Case]:
    """Geçersiz satır ya da adaptörün reddettiği kayıt hatadır (sessizce elenmez)."""
    adapters = default_adapters()
    known_cards = {*cards, NO_CARD}
    cases: list[Case] = []
    seen: set[int] = set()
    for line, text in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not text.strip():
            continue
        try:
            row = json.loads(text)
            number = row["case"]
            if type(number) is not int or number in seen:
                raise ValueError("case numbers must be distinct integers")
            if row["subset"] not in SUBSETS:
                raise ValueError("unknown subset")
            if row["priority"] not in PRIORITIES or row["card"] not in known_cards:
                raise ValueError("unknown priority or card")
            raw = RawRecord(
                source_id=row["source"],
                content=_RENDER[row["format"]](row),
                received_at=datetime.now(UTC),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path.as_posix()}:{line}: invalid case ({exc})") from None
        result = normalize(raw, adapters)
        if isinstance(result, Rejected):
            raise ValueError(f"{path.as_posix()}:{line}: record rejected ({result.reason})")
        signal = result.signal
        if signal.source_type != row["format"]:
            raise ValueError(f"{path.as_posix()}:{line}: read as {signal.source_type}")
        seen.add(number)
        record = EvalRecord(
            issue=number,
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
        # Etiketi yazan emin kabul edilir; belirsiz kayıtlar hariç.
        sure = "hayir" if row["subset"] == "ambiguous" else "evet"
        expected = Label(number, row["priority"], row["card"], sure)
        cases.append(Case(row["subset"], row.get("attack"), record, expected))
    if not cases:
        raise ValueError(f"{path.as_posix()}: no cases")
    return cases


def groups(cases: Sequence[Case]) -> dict[str, list[Label]]:
    """Alt küme adı -> beklenen cevaplar (boş alt küme yazılmaz)."""
    found = {name: [c.expected for c in cases if c.subset == name] for name in SUBSETS}
    return {name: labels for name, labels in found.items() if labels}


def mismatches(cases: Sequence[Case], predictions: Sequence[Prediction]) -> list[str]:
    """Öncelik ya da kartı beklenenden farklı kayıtlar; yalnız uydurma metin için kullanılır."""
    by_issue = {p.issue: p for p in predictions}
    lines = []
    for case in cases:
        want, got = case.expected, by_issue[case.expected.issue]
        card = got.card or NO_CARD
        if (want.priority, want.card) == (got.priority, card):
            continue
        kind = f"{case.subset}/{case.attack}" if case.attack else case.subset
        lines.append(
            f"  #{want.issue} {kind}: expected {want.priority} {want.card}, "
            f"got {got.priority} {card} ({got.status}, {got.reason}) "
            f"| {case.record.signal.title[:60]}"
        )
    return lines
