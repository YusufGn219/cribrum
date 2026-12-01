"""Puanlama ve gerileme kapısı.

Alt kümeler: `human` (insan etiketli), `external` (dış etiketleyici; insanın etiketlediği
kayıtlar hariç), `second` (ikinci bağımsız etiketleyici) ve `consensus` (iki yapay etiketleyicinin
hem öncelikte hem kartta aynı dediği kayıtlar). İnsan etiketi yoksa ölçülen şey doğruluk değil,
etiketleyiciyle uyumdur. Etiketleyiciler arası uyum ayrıca raporlanır. Oranlar sayıyla verilir.

Gerileme kapısı: bir alt kümede kaçırılan "acil" sayısı tabandakinden büyükse başarısız.
Tabandaki kayıtlarla ölçülen kayıtlar farklıysa karşılaştırma yapılmaz, hata verilir.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence

from cribrum.core.priority import PRIORITIES
from cribrum.evaluation.labeling import NO_CARD, Label
from cribrum.evaluation.predict import Prediction

URGENT = "acil"


def _percentile(values: Sequence[float], share: float) -> float:
    """En yakın sıra yöntemi."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def _subset(labels: Sequence[Label], predictions: Mapping[int, Prediction]) -> dict[str, object]:
    pairs = [(label, predictions[label.issue]) for label in labels]
    urgent = [(x, p) for x, p in pairs if x.priority == URGENT]
    carded = [(x, p) for x, p in pairs if x.card != NO_CARD]
    cardless = [(x, p) for x, p in pairs if x.card == NO_CARD]
    confusion = Counter((x.priority, p.priority or NO_CARD) for x, p in pairs)
    return {
        "records": len(pairs),
        "unsure_labels": sum(x.sure != "evet" for x, _ in pairs),
        "issues": sorted(x.issue for x, _ in pairs),
        "priority_correct": sum(x.priority == p.priority for x, p in pairs),
        # Her kayda etiketlerdeki en sık önceliği diyen sabit tahmin: karşılaştırma tabanı.
        "priority_majority": max(Counter(x.priority for x, _ in pairs).values()),
        "urgent_total": len(urgent),
        "urgent_missed": sum(p.priority != URGENT for _, p in urgent),
        # "acil" olmayan kayda "acil" denmesi.
        "urgent_false": sum(x.priority != URGENT and p.priority == URGENT for x, p in pairs),
        "card_total": len(carded),
        "card_correct": sum(x.card == p.card for x, p in carded),
        "no_card_total": len(cardless),
        "no_card_correct": sum(p.card is None for _, p in cardless),
        "escalated": sum(p.status != "suggested" for _, p in pairs),
        "confusion": {f"{gold}>{got}": count for (gold, got), count in sorted(confusion.items())},
    }


def kappa(pairs: Sequence[tuple[str, str]]) -> float | None:
    """Cohen kappa: rastlantıyla beklenenin üstündeki uyum. Tek sınıf varsa tanımsız."""
    total = len(pairs)
    observed = sum(a == b for a, b in pairs) / total
    first, second = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    chance = sum(count * second[value] for value, count in first.items()) / total**2
    return None if chance == 1 else round((observed - chance) / (1 - chance), 2)


def _agreement(one: Sequence[Label], other: Sequence[Label]) -> dict[str, object] | None:
    by_issue = {x.issue: x for x in other}
    both = [(x, by_issue[x.issue]) for x in one if x.issue in by_issue]
    if not both:
        return None
    return {
        "records": len(both),
        "priority": sum(a.priority == b.priority for a, b in both),
        "priority_kappa": kappa([(a.priority, b.priority) for a, b in both]),
        "card": sum(a.card == b.card for a, b in both),
        "card_kappa": kappa([(a.card, b.card) for a, b in both]),
    }


def score(
    predictions: Sequence[Prediction],
    human: Sequence[Label],
    external: Sequence[Label],
    second: Sequence[Label] = (),
) -> dict[str, object]:
    by_issue = {p.issue: p for p in predictions}
    human_issues = {x.issue for x in human}
    only_external = [x for x in external if x.issue not in human_issues]
    labelled = {x.issue for x in (*human, *external, *second)}
    missing = sorted(labelled - by_issue.keys())
    if missing:
        raise ValueError(f"no prediction for issue(s): {', '.join(map(str, missing))}")

    agreed_by = {x.issue: (x.priority, x.card) for x in second}
    consensus = [x for x in external if agreed_by.get(x.issue) == (x.priority, x.card)]
    report: dict[str, object] = {"subsets": {}}
    for name, labels in (
        ("human", human),
        ("external", only_external),
        ("second", second),
        ("consensus", consensus),
    ):
        if labels:
            report["subsets"][name] = _subset(labels, by_issue)

    report["agreements"] = {
        name: found
        for name, one, other in (
            ("human vs external", human, external),
            ("external vs second", external, second),
        )
        if (found := _agreement(one, other))
    }

    report.update(_run_stats(predictions))
    return report


def score_groups(
    predictions: Sequence[Prediction], groups: Mapping[str, Sequence[Label]]
) -> dict[str, object]:
    """Adı verilen alt kümeleri puanlar (uydurma kayıtlar); etiketleyiciler arası uyum yoktur."""
    by_issue = {p.issue: p for p in predictions}
    missing = sorted({x.issue for labels in groups.values() for x in labels} - by_issue.keys())
    if missing:
        raise ValueError(f"no prediction for issue(s): {', '.join(map(str, missing))}")
    return {
        "subsets": {name: _subset(labels, by_issue) for name, labels in groups.items()},
        "agreements": {},
        **_run_stats(predictions),
    }


def _run_stats(predictions: Sequence[Prediction]) -> dict[str, object]:
    stats: dict[str, object] = {
        "escalation_reasons": dict(
            sorted(Counter(p.reason for p in predictions if p.reason).items())
        )
    }
    seconds = [p.seconds for p in predictions if p.seconds is not None]
    if seconds:
        stats["latency_seconds"] = {
            "calls": len(seconds),
            "p50": round(_percentile(seconds, 0.5), 3),
            "p95": round(_percentile(seconds, 0.95), 3),
        }
    return stats


def baseline_of(report: Mapping[str, object]) -> dict[str, object]:
    return {
        name: {"issues": values["issues"], "urgent_missed": values["urgent_missed"]}
        for name, values in report["subsets"].items()
    }


def regressions(report: Mapping[str, object], baseline: Mapping[str, object]) -> list[str]:
    """Kapının bulduğu sorunlar; boşsa geçti."""
    current = baseline_of(report)
    problems = []
    for name, before in baseline.items():
        after = current.get(name)
        if after is None or after["issues"] != before["issues"]:
            problems.append(f"{name}: not comparable with the baseline (different records)")
        elif after["urgent_missed"] > before["urgent_missed"]:
            problems.append(
                f"{name}: missed urgent went up from {before['urgent_missed']} "
                f"to {after['urgent_missed']}"
            )
    return problems


def render(meta: Mapping[str, object], report: Mapping[str, object]) -> str:
    lines = [f"model: {meta.get('model')}  date: {meta.get('date')}"]
    for name, s in report["subsets"].items():
        lines += [
            f"[{name}] {s['records']} records ({s['unsure_labels']} unsure labels)",
            f"  priority correct: {s['priority_correct']}/{s['records']}"
            f"  (constant guess: {s['priority_majority']}/{s['records']})",
            f"  missed urgent: {s['urgent_missed']}/{s['urgent_total']}"
            f"  false urgent: {s['urgent_false']}",
            f"  card correct: {s['card_correct']}/{s['card_total']}"
            f"  no-card correct: {s['no_card_correct']}/{s['no_card_total']}",
            f"  escalated: {s['escalated']}/{s['records']}",
        ]
        order = [*reversed(PRIORITIES), NO_CARD]
        lines.append(
            "  confusion (label > system): "
            + ", ".join(
                f"{key}={s['confusion'][key]}"
                for key in sorted(
                    s["confusion"], key=lambda k: [order.index(v) for v in k.split(">")]
                )
            )
        )
    for name, a in report["agreements"].items():
        lines.append(
            f"{name}: priority {a['priority']}/{a['records']} (kappa {a['priority_kappa']}), "
            f"card {a['card']}/{a['records']} (kappa {a['card_kappa']})"
        )
    lines.append(f"escalation reasons: {report['escalation_reasons']}")
    if "latency_seconds" in report:
        t = report["latency_seconds"]
        lines.append(f"latency: p50 {t['p50']} s, p95 {t['p95']} s over {t['calls']} calls")
    return "\n".join(lines)
