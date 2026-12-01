"""Acil önceliğin kanıtı: makine kaynağı, aynı olayda pencere içinde makine bildirimi."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from cribrum.core.evidence import EVIDENCE_WINDOW, urgency_evidence

T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Fact:
    id: str
    source_type: str = "support_form"
    kind: str = "complaint"
    minutes: float = 0

    @property
    def time(self) -> datetime:
        return T0 + timedelta(minutes=self.minutes)


def test_window_is_sixty_minutes():
    assert timedelta(minutes=60) == EVIDENCE_WINDOW


@pytest.mark.parametrize("source_type", ["app_log", "status_page", "vehicle_telemetry"])
def test_urgent_machine_source_needs_no_evidence(source_type):
    signals = [Fact("u"), Fact("m", source_type, "warning")]

    assert urgency_evidence(signals, [1], by_code=[1]) == "machine"
    # Kullanıcı yazısı ve makine kaynağı birlikte acil diyorsa da makine.
    assert urgency_evidence(signals, [0, 1], by_code=[0, 1]) == "machine"


def test_depot_report_is_user_text_not_a_machine_source():
    # Bakım raporu insan yazısıdır: acil olsa da kanıt aranır.
    assert urgency_evidence([Fact("d", "depot_report", "error")], [0], by_code=[0]) == "unverified"


@pytest.mark.parametrize("source_type", ["app_log", "status_page", "vehicle_telemetry"])
def test_machine_signal_urgent_only_by_the_model_needs_evidence(source_type):
    alone = [Fact("m", source_type, "unknown")]

    assert urgency_evidence(alone, [0], by_code=[]) == "unverified"
    witness = Fact("w", "app_log", "error", 30)
    assert urgency_evidence([*alone, witness], [0], by_code=[]) == "verified"
    assert urgency_evidence(alone, [0], by_code=[], corroborated_elsewhere={"m"}) == "verified"


def test_one_code_urgent_machine_signal_keeps_machine():
    signals = [Fact("m", "app_log", "unknown"), Fact("c", "status_page", "outage")]

    assert urgency_evidence(signals, [0, 1], by_code=[1]) == "machine"
    # Kodla acil olan yalnız kullanıcı yazısıysa model türlü makine sinyali yetmez.
    mixed = [Fact("m", "app_log", "unknown"), Fact("u", kind="outage")]
    assert urgency_evidence(mixed, [0, 1], by_code=[1]) == "unverified"


@pytest.mark.parametrize("kind", ["outage", "degradation", "error"])
@pytest.mark.parametrize("minutes", [-60, 0, 60])
def test_machine_report_in_the_incident_within_the_window_verifies(kind, minutes):
    signals = [Fact("u"), Fact("m", "app_log", kind, minutes)]

    assert urgency_evidence(signals, [0], by_code=[0]) == "verified"


@pytest.mark.parametrize(
    "witness",
    [
        Fact("m", "app_log", "error", 61),
        Fact("m", "app_log", "error", -61),
        Fact("m", "app_log", "warning"),
        Fact("m", "status_page", "maintenance"),
        Fact("m", "app_log", "unknown"),
        # Başka kullanıcıların aynı şikâyeti kanıt değildir.
        Fact("m", "support_form", "outage"),
        Fact("m", "issue_tracker", "error"),
        Fact("m", "tanimsiz_kaynak", "outage"),
    ],
)
def test_other_reports_are_not_evidence(witness):
    assert urgency_evidence([Fact("u"), witness], [0], by_code=[0]) == "unverified"


def test_unknown_source_type_counts_as_user_text():
    signals = [Fact("u", "tanimsiz_kaynak", "outage")]

    assert urgency_evidence(signals, [0], by_code=[0]) == "unverified"


def test_evidence_found_in_another_incident_verifies():
    signals = [Fact("u"), Fact("v", minutes=5)]

    def evidence(urgent):
        return urgency_evidence(signals, urgent, by_code=urgent, corroborated_elsewhere={"v"})

    assert evidence([0, 1]) == "verified"
    # Acil olmayan sinyalin kanıtı sayılmaz.
    assert evidence([0]) == "unverified"


def test_urgent_signals_are_required():
    with pytest.raises(ValueError):
        urgency_evidence([Fact("u")], [], by_code=[])
