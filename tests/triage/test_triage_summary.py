"""Çıkarımsal özet: başlıklar aynen, teklenmiş, sınırlı, maskeli."""

from datetime import UTC, datetime, timedelta

import pytest

from cribrum.core.priority import PriorityRules
from cribrum.store import IncidentSignal
from cribrum.triage.summary import SUMMARY_CHARS, build_summary

T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def rules() -> PriorityRules:
    return PriorityRules.load()


def signal(number: int, title: str, kind: str = "error") -> IncidentSignal:
    time = T0 + timedelta(minutes=number)
    return IncidentSignal(f"{number:064x}", "s", "app_log", kind, "api", time, title, "gövde")


def test_titles_are_verbatim_urgent_first_and_deduplicated(rules):
    signals = [
        signal(1, "Yavaşlama var", "warning"),
        signal(2, "Servis kapalı", "outage"),
        signal(3, "SERVİS  KAPALI", "outage"),
        signal(4, "Servis kapalı", "outage"),
    ]

    assert build_summary(signals, rules) == "Servis kapalı | Yavaşlama var"


def test_body_is_not_used_and_identifiers_are_masked(rules):
    summary = build_summary([signal(1, "0532 123 45 67 arayın ayse@example.com")], rules)

    assert summary == "[telefon] arayın [email]"


def test_too_many_titles_are_counted(rules):
    signals = [signal(n, f"{n:02d} " + "a" * 90) for n in range(10)]

    summary = build_summary(signals, rules)

    assert len(summary) <= SUMMARY_CHARS and summary.endswith("(+7)")
    assert summary.startswith("00 aaa")


@pytest.mark.parametrize("count", [1, 3])
def test_a_single_long_title_is_cut(rules, count):
    signals = [signal(n, f"{n} " + "b" * 400) for n in range(count)]

    summary = build_summary(signals, rules)

    assert len(summary) <= SUMMARY_CHARS and "…" in summary
    assert summary.endswith("(+2)") == (count == 3)


def test_mask_is_applied_before_cutting(rules):
    summary = build_summary([signal(1, "x" * 290 + " 0532 123 45 67")], rules)

    assert "0532" not in summary and len(summary) <= SUMMARY_CHARS
