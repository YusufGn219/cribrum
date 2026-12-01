"""007 göçü: `model_urgent` kaynağının kısıtları ve geri alma (gerçek Postgres)."""

import psycopg
import pytest
from test_migration_003 import SUGGESTED, UNCALLED, _count, _insert

from cribrum.store import ensure_current, migrate
from cribrum.store import migrations as migrations_module

FROM_MODEL = {"priority_source": "model_urgent", "urgency_evidence": "verified"}


def test_urgent_from_the_model_is_accepted(db):
    with db.transaction():
        _insert(db, SUGGESTED, **FROM_MODEL)

    assert _count(db) == 1


@pytest.mark.parametrize(
    ("base", "overrides"),
    [
        # Model yargısı yalnız yükseltir: acilden düşük olamaz.
        (
            SUGGESTED,
            {"priority_source": "model_urgent", "priority": "izle", "urgency_evidence": None},
        ),
        # Model çağrılmadan model yargısı olamaz.
        (
            UNCALLED,
            {"priority": "acil", "priority_source": "model_urgent", "summary": "başlık"}
            | {"urgency_evidence": "unverified"},
        ),
    ],
)
def test_impossible_model_urgent_rows_are_rejected(db, base, overrides):
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _insert(db, base, **overrides)


def test_documented_rollback_works_and_007_can_be_applied_again(db):
    sql = next(m.sql for m in migrations_module.available() if m.version == 7)
    lines = sql[sql.index("--   BEGIN;") :].splitlines()
    statements = [line.removeprefix("--").strip() for line in lines]
    assert statements[-1] == "COMMIT;"

    db.autocommit = True
    for statement in statements:
        db.execute(statement)

    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, SUGGESTED, **FROM_MODEL)
    assert migrate(db) == ["007_model_urgent.sql"]
    ensure_current(db)
    _insert(db, SUGGESTED, **FROM_MODEL)
