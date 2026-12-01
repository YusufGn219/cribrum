"""Artımlı gruplama: sonuç baştan hesapla aynı olmalı (gerçek Postgres)."""

import random
from datetime import timedelta

import psycopg
import pytest
from test_group_signals import START, _load, _rows, _signal

from cribrum.core.grouping import GROUPING_WINDOW, group_points
from cribrum.grouping import group_signals
from cribrum.store import load_grouping_scope, update_signal

ENTITIES = ["payment", "search", "database", "unknown"]


def _expected(conn: psycopg.Connection) -> tuple[list, dict]:
    """Veritabanındaki bütün sinyallerin saf kuralla baştan hesabı."""
    with conn.transaction():
        points = load_grouping_scope(conn, window=GROUPING_WINDOW, full=True).points
    incidents = group_points(points)
    rows = sorted(
        (
            i.id,
            i.first_at,
            i.last_at,
            len(i.signal_ids),
            list(i.entities),
            list(i.source_types),
            list(i.kinds),
        )
        for i in incidents
    )
    return rows, {s: i.id for i in incidents for s in i.signal_ids}


def _actual(conn: psycopg.Connection) -> tuple[list, dict]:
    rows = _rows(
        conn,
        "SELECT id, first_at, last_at, signal_count, entities, source_types, kinds FROM incidents",
    )
    return sorted(rows), dict(_rows(conn, "SELECT id, incident_id FROM signals"))


def _flags(conn: psycopg.Connection) -> list[tuple]:
    return _rows(conn, "SELECT id, needs_triage FROM incidents ORDER BY id")


def _random_values(rng: random.Random, clock: float) -> dict:
    # Arada geç gelen (geçmiş zamanlı) kayıtlar da olur.
    late = rng.random() < 0.15
    return {
        "minutes": rng.uniform(0, clock) if late else clock,
        "entity": rng.choice(ENTITIES),
        "kind": rng.choice(["error", "complaint", "unknown"]),
        "source_type": rng.choice(["app_log", "status_page"]),
        "dedup_key": f"k{rng.randrange(12)}" if rng.random() < 0.15 else None,
    }


@pytest.mark.parametrize("seed", range(12))
def test_random_streams_match_a_full_recomputation(db, seed):
    rng = random.Random(seed)
    clock = 0.0
    stored = []
    for step in range(15):
        batch = []
        for number in range(rng.randrange(1, 6)):
            clock += rng.choice([1, 5, 14, 15, 16, 40])
            values = _random_values(rng, clock)
            batch.append(_signal(f"s{step}-{number}", values.pop("minutes"), **values))
        _load(db, *batch)
        stored.extend(batch)
        # Bazen var olan sinyaller yerinde değişir (yeniden işleme gibi).
        if rng.random() < 0.4:
            with db.transaction():
                for index in rng.sample(range(len(stored)), min(2, len(stored))):
                    raw, signal = stored[index]
                    values = _random_values(rng, clock)
                    minutes = values.pop("minutes")
                    changed = signal.model_copy(
                        update={**values, "occurred_at": START + timedelta(minutes=minutes)}
                    )
                    update_signal(db, changed)
                    stored[index] = (raw, changed)

        group_signals(db)

        assert _actual(db) == _expected(db), f"seed={seed} step={step}"
        # Tam hesap artımlının bıraktığında hiçbir şey bulmamalı (bayraklar dahil).
        flags = _flags(db)
        again = group_signals(db, full=True)
        assert (again.new, again.updated, again.removed) == (0, 0, 0)
        assert _flags(db) == flags
        # Bayraklar bazen kapanır; sonraki adımda yeniden açılma da sınanır.
        if rng.random() < 0.5:
            with db.transaction():
                db.execute("UPDATE incidents SET needs_triage = false")


def test_old_unrelated_incidents_are_left_out(db):
    _load(db, _signal("old"), _signal("keyed", 1, entity="search", dedup_key="k"))
    _load(db, _signal("recent", 500, entity="database"))
    group_signals(db)

    _load(db, _signal("new", 510, entity="unknown", dedup_key="k"))
    with db.transaction():
        scope = load_grouping_scope(db, window=GROUPING_WINDOW)
        titles = {
            row[0]
            for row in db.execute(
                "SELECT title FROM signals WHERE id = ANY(%s)", ([p.id for p in scope.points],)
            )
        }

    # "old" ne zaman penceresinde ne de aynı anahtarda: okunmaz.
    assert titles == {"keyed", "recent", "new"}
    report = group_signals(db)
    assert (report.signals, report.incidents) == (4, 3)
    assert _actual(db) == _expected(db)


def test_a_change_is_seen_even_though_the_link_stays(db):
    pair = _signal("a")
    _load(db, pair, _signal("b", 5))
    group_signals(db)

    with db.transaction():
        update_signal(db, pair[1].model_copy(update={"entity": "search"}))
    report = group_signals(db)

    assert report.incidents == 2
    assert _actual(db) == _expected(db)
    assert _rows(db, "SELECT count(*) FROM signals WHERE needs_grouping") == [(0,)]


def test_nothing_waiting_reads_nothing(db):
    _load(db, _signal("a"))
    group_signals(db)

    with db.transaction():
        scope = load_grouping_scope(db, window=GROUPING_WINDOW)

    assert (scope.points, scope.stored, scope.waiting) == ([], {}, [])
