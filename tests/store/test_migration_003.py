"""003 göçü: triyaj sonuç tablosu ve tutarlılık kısıtları (gerçek Postgres)."""

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from cribrum.core.schema import Provenance, RawRecord, Signal
from cribrum.store import ensure_current, insert_raw, insert_signal, migrate
from cribrum.store import migrations as migrations_module

RECEIVED = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
INCIDENT_ID = "a" * 64

SUGGESTED = {
    "incident_id": INCIDENT_ID,
    "signal_ids": ["s1", "s2"],
    "cited_signal_ids": ["s1"],
    "status": "suggested",
    "escalation_reason": None,
    "pack": "saas",
    "pack_method": "source",
    "pack_scores": {"saas": 3.5},
    "candidates": [{"runbook_id": "PAY-01", "score": 3.5}],
    "runbook_id": "PAY-01",
    "priority": "acil",
    "priority_source": "kind",
    "urgency_evidence": "machine",
    "summary": "özet",
    "suggested_action": "adım",
    "model": "test-model",
    "attempts": 1,
    "duration_seconds": 1.5,
    "prompt_tokens": 100,
    "completion_tokens": 20,
}
# Model çağrılmadan yükseltilen sonuç.
UNCALLED = {
    **SUGGESTED,
    "cited_signal_ids": [],
    "status": "escalated",
    "escalation_reason": "no_procedure",
    "pack": None,
    "pack_method": "none",
    "pack_scores": {},
    "candidates": [],
    "runbook_id": None,
    "priority": None,
    "priority_source": None,
    "urgency_evidence": None,
    "summary": None,
    "suggested_action": None,
    "model": None,
    "attempts": 0,
    "duration_seconds": None,
    "prompt_tokens": None,
    "completion_tokens": None,
}


def _insert(conn: psycopg.Connection, base: dict, **overrides) -> None:
    values = {**base, **overrides}
    for column in ("pack_scores", "candidates"):
        if values[column] is not None:
            values[column] = Jsonb(values[column])
    columns = ", ".join(values)
    placeholders = ", ".join(f"%({name})s" for name in values)
    conn.execute(f"INSERT INTO triage_results ({columns}) VALUES ({placeholders})", values)


def _count(conn: psycopg.Connection) -> int:
    with conn.transaction():
        return conn.execute("SELECT count(*) FROM triage_results").fetchone()[0]


@pytest.mark.parametrize(
    ("base", "overrides"),
    [
        (SUGGESTED, {}),
        (SUGGESTED, {"pack_method": "keywords", "cited_signal_ids": []}),
        (SUGGESTED, {"pack_method": "forced", "duration_seconds": None}),
        (UNCALLED, {}),
        (UNCALLED, {"escalation_reason": "ambiguous_pack", "pack_method": "ambiguous"}),
        (UNCALLED, {"pack": "saas", "pack_method": "source"}),
        # Model çağrıldı, yanıt kullanılamadı.
        (UNCALLED, {"escalation_reason": "invalid_output", "attempts": 2, "model": "m"}),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unknown_signal"}
            | {"cited_signal_ids": ["uydurma"]},
        ),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unknown_runbook"}
            | {"runbook_id": "YOK-99", "priority": None, "priority_source": None}
            | {"urgency_evidence": None},
        ),
        # Model çağrılmadan yükseltilen sonuçta da kod önceliği ve kanıt durumu durur.
        (
            UNCALLED,
            {"priority": "acil", "priority_source": "phrase", "summary": "başlık"}
            | {"urgency_evidence": "unverified"},
        ),
        (SUGGESTED, {"priority": "mudahale", "urgency_evidence": None}),
        (SUGGESTED, {"priority_source": "model_kind", "urgency_evidence": "verified"}),
        (
            SUGGESTED,
            {"priority": "izle", "priority_source": "unprompted"} | {"urgency_evidence": None},
        ),
        # Kanıtsız acil: öneri tam, ama yükseltilmiş.
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"urgency_evidence": "unverified"},
        ),
        # Başka nedenle yükseltilen kanıtsız acil o nedeni korur.
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unknown_signal"}
            | {"cited_signal_ids": ["S9"], "suggested_action": None}
            | {"urgency_evidence": "unverified"},
        ),
        (
            UNCALLED,
            {"escalation_reason": "invalid_output", "attempts": 2, "model": "m"}
            | {"priority": "acil", "priority_source": "kind", "urgency_evidence": "unverified"},
        ),
    ],
)
def test_consistent_rows_are_accepted(db, base, overrides):
    with db.transaction():
        _insert(db, base, **overrides)

    assert _count(db) == 1


@pytest.mark.parametrize(
    ("base", "overrides"),
    [
        (SUGGESTED, {"runbook_id": None}),
        (SUGGESTED, {"priority": None}),
        (SUGGESTED, {"summary": None}),
        (SUGGESTED, {"summary": " \n "}),
        (SUGGESTED, {"suggested_action": None}),
        (SUGGESTED, {"suggested_action": ""}),
        (SUGGESTED, {"escalation_reason": "no_procedure"}),
        (SUGGESTED, {"pack": None, "pack_method": "none"}),
        (SUGGESTED, {"attempts": 0, "model": None}),
        (SUGGESTED, {"runbook_id": "PAY-02"}),
        (SUGGESTED, {"cited_signal_ids": ["s3"]}),
        (SUGGESTED, {"cited_signal_ids": [None]}),
        (SUGGESTED, {"signal_ids": []}),
        (SUGGESTED, {"signal_ids": ["s1", None]}),
        (SUGGESTED, {"incident_id": "kısa"}),
        (SUGGESTED, {"status": "done"}),
        (SUGGESTED, {"priority": "yuksek"}),
        (SUGGESTED, {"priority_source": None}),
        (SUGGESTED, {"priority_source": "model"}),
        (UNCALLED, {"priority": "acil"}),
        (UNCALLED, {"priority_source": "kind"}),
        (UNCALLED, {"priority": "acil", "priority_source": "model_kind"}),
        (SUGGESTED, {"model": None}),
        (SUGGESTED, {"attempts": -1}),
        (SUGGESTED, {"duration_seconds": -0.1}),
        (SUGGESTED, {"duration_seconds": float("nan")}),
        (SUGGESTED, {"prompt_tokens": -1}),
        (SUGGESTED, {"pack": ""}),
        (SUGGESTED, {"pack_method": "guess"}),
        (SUGGESTED, {"pack_scores": []}),
        (SUGGESTED, {"candidates": {}}),
        (UNCALLED, {"escalation_reason": None}),
        (UNCALLED, {"escalation_reason": "other"}),
        (UNCALLED, {"escalation_reason": "invalid_output"}),
        (UNCALLED, {"model": "m"}),
        (UNCALLED, {"prompt_tokens": 1}),
        (UNCALLED, {"duration_seconds": 1.0}),
        (UNCALLED, {"escalation_reason": "ambiguous_pack"}),
        (UNCALLED, {"pack_method": "ambiguous"}),
        (UNCALLED, {"pack": "saas"}),
        (UNCALLED, {"pack_method": "source"}),
        (UNCALLED, {"attempts": None}),
        (UNCALLED, {"pack_scores": None}),
        # Modelin "uygun kart yok" seçeneği yok: bu nedenler yalnız çağrısız yazılır.
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "no_procedure"}
            | {"runbook_id": None, "suggested_action": None},
        ),
        (
            UNCALLED,
            {"escalation_reason": "ambiguous_pack", "pack_method": "ambiguous"}
            | {"attempts": 1, "model": "m"},
        ),
        # Kanıt alanı ancak ve ancak acil öncelikte dolu.
        (SUGGESTED, {"urgency_evidence": None}),
        (SUGGESTED, {"priority": "mudahale"}),
        (UNCALLED, {"urgency_evidence": "machine"}),
        (SUGGESTED, {"urgency_evidence": "kanitli"}),
        # Doğrulanmamış acil öneri olamaz; kanıt nedeni kanıtsızlık ister.
        (SUGGESTED, {"urgency_evidence": "unverified"}),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"urgency_evidence": "verified"},
        ),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"priority": "mudahale", "urgency_evidence": None},
        ),
        # Kanıt yüzünden yükseltilen öneri tamdır.
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"urgency_evidence": "unverified", "suggested_action": None},
        ),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"urgency_evidence": "unverified", "runbook_id": "PAY-02"},
        ),
        (
            SUGGESTED,
            {"status": "escalated", "escalation_reason": "unverified_urgent"}
            | {"urgency_evidence": "unverified", "cited_signal_ids": ["s3"]},
        ),
        (UNCALLED, {"priority": "izle", "priority_source": "unprompted"}),
        (SUGGESTED, {"priority_source": "uydurma"}),
    ],
)
def test_inconsistent_rows_are_rejected(db, base, overrides):
    violations = (psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)
    with pytest.raises(violations), db.transaction():
        _insert(db, base, **overrides)

    assert _count(db) == 0


def test_history_survives_deleting_and_rebuilding_incidents(db):
    with db.transaction():
        db.execute(
            "INSERT INTO incidents (id, first_at, last_at, signal_count, entities, "
            "source_types, kinds, needs_triage) VALUES (%s, %s, %s, 1, '{payment}', "
            "'{app_log}', '{}', false)",
            (INCIDENT_ID, RECEIVED, RECEIVED),
        )
        _insert(db, SUGGESTED)
        db.execute("DELETE FROM incidents")

    with db.transaction():
        assert db.execute("SELECT incident_id FROM triage_results").fetchall() == [(INCIDENT_ID,)]


def test_existing_data_survives_003(empty_db, monkeypatch):
    every = migrations_module.available()
    up_to_002 = [m for m in every if m.version <= 2]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_002)
    migrate(empty_db)

    raw = RawRecord(source_id="synthetic-test", content="sinyal", received_at=RECEIVED)
    signal = Signal(
        raw_ref=raw.raw_id,
        source_id=raw.source_id,
        source_type="app_log",
        received_at=RECEIVED,
        title="Ödeme hatası",
        confidence=0.5,
        provenance=Provenance(adapter="test", adapter_version="1.0", method="deterministic"),
    )
    with empty_db.transaction():
        insert_raw(empty_db, raw)
        insert_signal(empty_db, signal)

    def snapshot() -> list:
        with empty_db.transaction():
            return empty_db.execute(
                "SELECT xmin::text, to_jsonb(t) FROM signals t ORDER BY id"
            ).fetchall()

    before = snapshot()
    up_to_003 = [m for m in every if m.version <= 3]
    monkeypatch.setattr(migrations_module, "available", lambda: up_to_003)

    assert migrate(empty_db) == ["003_triage_results.sql"]
    ensure_current(empty_db)
    assert snapshot() == before
    assert _count(empty_db) == 0


def _documented_rollback(version: int) -> list[str]:
    sql = next(m.sql for m in migrations_module.available() if m.version == version)
    lines = sql[sql.index("--   BEGIN;") :].splitlines()
    statements = [line.removeprefix("--").strip() for line in lines]
    assert statements[-1] == "COMMIT;"
    return statements


def test_documented_rollback_works_and_003_can_be_applied_again(db):
    db.autocommit = True
    # 004'ün tablosu 003'e yabancı anahtarla bağlı: önce 004 geri alınır.
    for version in (4, 3):
        for statement in _documented_rollback(version):
            db.execute(statement)

    assert db.execute("SELECT to_regclass('triage_results')").fetchone() == (None,)
    assert migrate(db) == ["003_triage_results.sql", "004_feedback.sql"]
    ensure_current(db)


def test_003_rollback_is_refused_while_004_is_applied(db):
    db.autocommit = True
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        for statement in _documented_rollback(3):
            db.execute(statement)
    db.execute("ROLLBACK")

    assert db.execute("SELECT to_regclass('triage_results')").fetchone() is not None
    ensure_current(db)
