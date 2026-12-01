"""008 göçü: modelin yükselttiği acil insana gider; kısıtlar ve geri alma (gerçek Postgres)."""

import psycopg
import pytest
from test_migration_003 import SUGGESTED, _count, _insert
from test_migration_007 import FROM_MODEL, _rollback

from cribrum.store import ensure_current, migrate


def test_model_urgent_row_keeps_the_card_and_the_evidence(db):
    with db.transaction():
        _insert(db, SUGGESTED, **FROM_MODEL)
        _insert(db, SUGGESTED, **FROM_MODEL | {"urgency_evidence": "unverified"})

    assert _count(db) == 2


@pytest.mark.parametrize(
    "overrides",
    [
        # Model kaynaklı acil öneri olarak kalamaz.
        {"priority_source": "model_urgent", "urgency_evidence": "verified"},
        # Neden yalnız model kaynağıyla yazılır.
        FROM_MODEL | {"priority_source": "kind", "urgency_evidence": "machine"},
        # Bu nedenle de öneri tamdır: eylemsiz olmaz.
        FROM_MODEL | {"suggested_action": None},
        FROM_MODEL | {"runbook_id": "YOK-99"},
        FROM_MODEL | {"cited_signal_ids": ["uydurma"]},
    ],
)
def test_inconsistent_model_urgent_rows_are_rejected(db, overrides):
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _insert(db, SUGGESTED, **overrides)


def test_documented_rollback_works_and_008_can_be_applied_again(db):
    db.autocommit = True
    for statement in _rollback(8):
        db.execute(statement)

    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, SUGGESTED, **FROM_MODEL)
    assert migrate(db) == ["008_model_urgent_escalation.sql"]
    ensure_current(db)
    _insert(db, SUGGESTED, **FROM_MODEL)
