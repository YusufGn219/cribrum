"""Otonom araç filosu paketi: örnek sinyaller çekirdeğe dokunmadan uçtan uca çalışır.

Kartları ve örnekleri çekirdeği bilmeyen bir yapay zekâ ajanı yazdı; beklenen kartlar bu
yüzden de iyimser sayılır (kartı yazan örneği de yazdı).
"""

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cribrum.adapters import default_adapters
from cribrum.core.adapter import Normalized, normalize
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.packs.fleet.samples import SOURCE_IDS, load_samples, raw_record
from cribrum.store import IncidentSignal
from cribrum.triage import PackRouter

RECEIVED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SRC = Path(__file__).resolve().parents[2] / "src" / "cribrum"
# Eşiğin altında kalan örnekler: kart yok, insana gider. 2026-12-01'de {4, 6, 10} idi; kartlara
# gündelik anlatım belirtileri eklenince (2026-12-02) boşaldı. Yeni bir örnek bu listeye girerse
# kart ya da eşik gözden geçirilmelidir.
BELOW_THRESHOLD: set[int] = set()


@pytest.fixture(scope="module")
def router() -> PackRouter:
    return PackRouter({name: load_pack(name) for name in PACK_NAMES})


def _signal(sample) -> IncidentSignal:
    result = normalize(raw_record(sample, RECEIVED), default_adapters())
    assert isinstance(result, Normalized), result
    s = result.signal
    return IncidentSignal(
        s.id, s.source_id, s.source_type, s.kind, s.entity, s.occurred_at, s.title, s.body
    )


def test_samples_match_the_planned_shape():
    samples = load_samples()

    assert len(samples) == 15
    assert Counter(s.format for s in samples) == {
        "vehicle_telemetry": 6,
        "depot_report": 5,
        "support_form": 4,
    }
    assert {s.expected_card for s in samples} - {"yok"} == {
        c.id for c in load_pack("fleet").runbooks
    }
    assert load_pack("fleet").source_ids == tuple(SOURCE_IDS.values())


def test_every_sample_goes_through_the_adapter_of_its_format():
    for sample in load_samples():
        result = normalize(raw_record(sample, RECEIVED), default_adapters())

        assert isinstance(result, Normalized), (sample.id, result)
        assert result.signal.source_type == sample.format


def test_each_sample_routes_to_the_fleet_pack_by_its_source(router):
    for sample in load_samples():
        routing = router.route([_signal(sample)])

        assert (routing.method, routing.pack) == ("source", "fleet"), sample.id


def test_the_expected_card_is_a_candidate_except_for_the_known_misses(router):
    for sample in load_samples():
        ids = [m.runbook.id for m in router.route([_signal(sample)]).candidates]

        if sample.expected_card == "yok" or sample.id in BELOW_THRESHOLD:
            assert sample.expected_card not in ids, sample.id
        else:
            assert sample.expected_card in ids, (sample.id, ids)


def test_scenario_signals_group_into_one_incident_with_the_right_card(router):
    # Aynı senaryonun sinyalleri birlikte de aynı kartı bulur (olay düzeyinde yönlendirme).
    by_scenario: dict[str, list[IncidentSignal]] = {}
    for sample in load_samples():
        if sample.scenario != "single":
            by_scenario.setdefault(sample.scenario, []).append(_signal(sample))

    for scenario, card in (("A", "FLT-01"), ("B", "FLT-02"), ("C", "FLT-03")):
        routing = router.route(by_scenario[scenario])

        assert routing.pack == "fleet"
        assert routing.candidates[0].runbook.id == card, scenario


def test_fleet_adapters_use_their_own_entity_file(entities):
    from cribrum.adapters import default_adapters as build

    # Ortak liste filo adaptörlerine verilmez: ortak listede `perception` diye bir varlık yok.
    assert "lidar" not in entities.aliases
    names = {s.entity for s in map(_signal, load_samples())}
    assert {"teleop", "perception", "localization", "power"} <= names
    assert build(entities)[1].entities.aliases.get("lidar") == "perception"


def test_the_core_does_not_know_the_fleet_pack():
    for path in (SRC / "core").glob("*.py"):
        text = path.read_text(encoding="utf-8")

        assert "fleet" not in text.lower(), path.name
        assert "depot_report" not in text, path.name
        # `vehicle_telemetry` genel bir makine kaynağı türüdür (`app_log` gibi); çekirdekte yalnız
        # kanıt kuralının makine kaynağı listesinde geçer (2026-12-01 kararı).
        if path.name != "evidence.py":
            assert "vehicle_telemetry" not in text, path.name
