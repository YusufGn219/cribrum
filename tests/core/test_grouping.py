"""Gruplama kuralı (veritabanısız)."""

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from cribrum.core.grouping import SignalPoint, group_points
from cribrum.core.schema import stable_hash

START = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
WINDOW = timedelta(minutes=15)
SECOND = timedelta(seconds=1)


def _point(
    name: str,
    after: timedelta = timedelta(),
    entity: str = "payment",
    kind: str = "error",
    source_type: str = "app_log",
    key: str | None = None,
) -> SignalPoint:
    return SignalPoint(name, START + after, entity, kind, source_type, key)


def _members(points) -> list[tuple[str, ...]]:
    return [incident.signal_ids for incident in group_points(points)]


def test_no_signals_no_incidents():
    assert group_points([]) == []


def test_window_is_inclusive_at_fifteen_minutes():
    assert _members([_point("a"), _point("b", WINDOW)]) == [("a", "b")]
    assert _members([_point("a"), _point("b", WINDOW + SECOND)]) == [("a",), ("b",)]


def test_window_is_measured_from_the_last_signal():
    chain = [_point(name, n * WINDOW) for n, name in enumerate("abcd")]
    late = _point("e", 4 * WINDOW + SECOND)

    assert _members([*chain, late]) == [("a", "b", "c", "d"), ("e",)]


def test_different_kinds_and_sources_merge_into_one_incident():
    points = [
        _point("a", kind="error"),
        _point("b", SECOND, kind="complaint", source_type="support_form"),
        _point("c", 2 * SECOND, kind="unknown", source_type="issue_tracker"),
    ]

    [incident] = group_points(points)

    assert incident.id == stable_hash("incident/v1", "a")
    assert (incident.first_at, incident.last_at) == (START, START + 2 * SECOND)
    assert incident.entities == ("payment",)
    assert incident.source_types == ("app_log", "issue_tracker", "support_form")
    assert incident.kinds == ("complaint", "error")


def test_different_entities_stay_apart():
    assert _members([_point("a"), _point("b", entity="search")]) == [("a",), ("b",)]


def test_unknown_entity_stays_separate():
    points = [_point("a", entity="unknown"), _point("b", SECOND, entity="unknown")]

    assert _members(points) == [("a",), ("b",)]


def test_unknown_entity_joins_only_by_dedup_key():
    points = [
        _point("a", key="k"),
        _point("b", timedelta(days=30), entity="unknown", kind="unknown", key="k"),
        _point("c", timedelta(days=30) + SECOND, entity="unknown"),
    ]

    first, second = group_points(points)

    assert first.signal_ids == ("a", "b")
    assert first.entities == ("payment", "unknown")
    assert first.kinds == ("error",)
    assert second.signal_ids == ("c",)


def test_incident_without_a_known_kind_has_no_kinds():
    [incident] = group_points([_point("a", kind="unknown")])

    assert incident.kinds == ()


def test_signal_matching_two_incidents_merges_them():
    points = [
        _point("a", entity="search", key="k"),
        _point("b", SECOND),
        _point("c", 2 * SECOND, key="k"),
        # Birleşen olayın iki varlığı da, anahtarı da eşleşmeye devam eder.
        _point("d", 3 * SECOND, entity="search"),
        _point("e", timedelta(days=1), entity="unknown", key="k"),
    ]

    [incident] = group_points(points)

    assert incident.signal_ids == ("a", "b", "c", "d", "e")
    assert incident.id == stable_hash("incident/v1", "a")


def test_merge_carries_the_absorbed_keys_and_entities():
    minute = timedelta(minutes=1)
    points = [
        # Büyük olay: birleşmede hedef budur.
        _point("a1", key="main"),
        _point("a2", minute),
        _point("a3", 2 * minute),
        # Küçük olay: iki varlık ('search', 'auth') ve kendi anahtarı.
        _point("b1", 3 * minute, entity="search", key="other"),
        _point("b2", 4 * minute, entity="auth", key="other"),
    ]
    assert len(group_points(points)) == 2
    # Birleştiren sinyal 'auth' varlığını da 'other' anahtarını da taşımaz.
    merging = _point("c", 5 * minute, entity="search", key="main")
    later = [
        _point("d", 6 * minute, entity="auth"),
        _point("e", timedelta(days=1), entity="unknown", key="other"),
    ]

    [incident] = group_points([*points, merging, *later])

    assert incident.signal_ids == ("a1", "a2", "a3", "b1", "b2", "c", "d", "e")
    assert incident.entities == ("auth", "payment", "search", "unknown")


def test_equal_times_are_ordered_by_signal_id():
    [incident] = group_points([_point("b"), _point("a")])

    assert incident.signal_ids == ("a", "b")
    assert incident.id == stable_hash("incident/v1", "a")


def test_result_does_not_depend_on_input_order():
    generator = random.Random(7)
    points = [
        _point(
            f"s{n:03}",
            timedelta(minutes=generator.randrange(0, 2000)),
            entity=generator.choice(["payment", "search", "auth", "unknown"]),
            kind=generator.choice(["error", "complaint", "unknown"]),
            key=generator.choice([None] * 20 + ["k1", "k2", "k3"]),
        )
        for n in range(200)
    ]
    expected = group_points(points)

    for _ in range(5):
        generator.shuffle(points)
        assert group_points(points) == expected
    assert sorted(i for incident in expected for i in incident.signal_ids) == sorted(
        p.id for p in points
    )


def test_new_incident_needs_triage():
    [incident] = group_points([_point("a")])

    assert incident.to_row(None).needs_triage is True


def test_new_information_rule():
    [before] = group_points([_point("a")])
    stored = replace(before.to_row(None), needs_triage=False)

    def row_after(extra: SignalPoint):
        [after] = group_points([_point("a"), extra])
        return after.to_row(stored)

    # Aynı kaynak türü ve tür (ya da bilinmeyen tür): saklanan değer korunur.
    assert row_after(_point("b", SECOND)).needs_triage is False
    assert row_after(_point("b", SECOND, kind="unknown")).needs_triage is False
    assert row_after(_point("b", SECOND)).signal_count == 2
    # Yeni kaynak türü ya da yeni tür.
    assert row_after(_point("b", SECOND, source_type="support_form")).needs_triage is True
    assert row_after(_point("b", SECOND, kind="outage")).needs_triage is True
    # Açık kalmış bayrak yeni bilgi olmasa da açık kalır.
    assert before.to_row(replace(stored, needs_triage=True)).needs_triage is True
    # Birleşen olaydan devralınan bayrak da açar.
    assert before.to_row(stored, inherited_triage=True).needs_triage is True
