"""009 göçü: kartı bulunamayan olayda model yalnız acil yargısı için çağrılmış olabilir."""

import psycopg
import pytest
from test_migration_003 import SUGGESTED, UNCALLED, _count, _insert
from test_migration_007 import _rollback

from cribrum.store import ensure_current, migrate

CALLED = {
    "model": "m",
    "attempts": 1,
    "duration_seconds": 1.0,
    "prompt_tokens": 10,
    "completion_tokens": 3,
}


CARDLESS_URGENT = {
    "escalation_reason": "model_urgent",
    "priority": "acil",
    "priority_source": "model_urgent",
    "urgency_evidence": "unverified",
}


@pytest.mark.parametrize(
    "overrides",
    [
        # Acil yargısı için çağrıldı, acil değil: neden yine kart yok.
        CALLED,
        CALLED | {"escalation_reason": "ambiguous_pack", "pack_method": "ambiguous"},
        # Çağrıldı ve model acil dedi: kart yok, neden `model_urgent`.
        CALLED | CARDLESS_URGENT,
        CALLED | CARDLESS_URGENT | {"pack_method": "ambiguous"},
    ],
)
def test_a_card_less_escalation_may_record_a_model_call(db, overrides):
    with db.transaction():
        _insert(db, UNCALLED, **overrides)

    assert _count(db) == 1


@pytest.mark.parametrize(
    ("base", "overrides"),
    [
        # Çağrısız (attempts = 0) satır yalnız bu iki nedenle yazılır.
        (UNCALLED, {"escalation_reason": None}),
        (UNCALLED, {"escalation_reason": "invalid_output"}),
        (UNCALLED, {"escalation_reason": "model_urgent", "priority": "acil"}),
        # Model çağrılmışsa model adı da yazılır; çağrılmamışsa yazılmaz.
        (UNCALLED, {"model": "m"}),
        (UNCALLED, CALLED | {"model": None}),
        # Çağrısız sonuçta kullanım sayıları olmaz.
        (UNCALLED, {"prompt_tokens": 1}),
        # Kartlı öneri çağrısız olamaz.
        (SUGGESTED, {"attempts": 0, "model": None}),
        # Kartsız `model_urgent` satırı eylem ya da dayanak taşıyamaz ve kartsızlığın nedeni
        # (aday yok ya da paket belirsiz) satırda görünmelidir.
        (UNCALLED, CALLED | CARDLESS_URGENT | {"suggested_action": "adım"}),
        (UNCALLED, CALLED | CARDLESS_URGENT | {"cited_signal_ids": ["s1"]}),
        (
            UNCALLED,
            CALLED
            | CARDLESS_URGENT
            | {"pack_method": "source", "pack": "saas"}
            | {"candidates": [{"runbook_id": "PAY-01", "score": 3.5}]},
        ),
        # Kartlı `model_urgent` satırı hâlâ tam olmak zorunda.
        (
            SUGGESTED,
            {"escalation_reason": "model_urgent", "status": "escalated"}
            | {"priority_source": "model_urgent", "suggested_action": None},
        ),
    ],
)
def test_other_rows_still_need_a_call_or_a_card_less_reason(db, base, overrides):
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _insert(db, base, **overrides)


def test_documented_rollback_works_and_009_can_be_applied_again(db):
    db.autocommit = True
    for statement in _rollback(9):
        db.execute(statement)

    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, UNCALLED, **CALLED)
    assert migrate(db) == ["009_urgent_check_without_card.sql"]
    ensure_current(db)
    _insert(db, UNCALLED, **CALLED)
