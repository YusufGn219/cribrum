"""Takma adlar: Türkçe duyarsız eşleşme, ekler, uzun eşleşme önceliği, belirsizlikte unknown."""

import pytest

from cribrum.core.entities import UNKNOWN, EntityMap, fold

MAP = EntityMap.from_mapping(
    {
        "payment": ["payment-svc", "Ödeme API", "ödeme", "iade"],
        "auth": ["auth-svc", "giriş", "oturum"],
        "api": ["api-gateway", "API"],
    }
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ÖDEME", "odeme"),
        ("Ödeme", "odeme"),
        ("İade", "iade"),
        ("IADE", "iade"),
        ("ıslak", "islak"),
        ("API", "api"),
        ("Şikâyet", "sikayet"),
        ("ĞÜŞÇÖ ğüşçö", "gusco gusco"),
        ("payment-svc", "payment svc"),
        ("  çok   boşluk  ", "cok bosluk"),
    ],
)
def test_fold_is_case_accent_and_dotless_i_insensitive(text, expected):
    assert fold(text) == expected


@pytest.mark.parametrize(
    "name", ["payment-svc", "PAYMENT-SVC", "payment_svc", "Ödeme API", "ODEME API", "payment"]
)
def test_resolve_maps_aliases_and_the_entity_name_itself(name):
    assert MAP.resolve(name) == "payment"


@pytest.mark.parametrize("name", ["inventory-svc", "", None, "payment-svc-v2"])
def test_resolve_unknown_or_partial_names(name):
    assert MAP.resolve(name) == UNKNOWN


def test_resolve_many_needs_a_single_entity():
    assert MAP.resolve_many(["payment-svc", "Ödeme API"]) == "payment"
    assert MAP.resolve_many(["payment-svc", "auth-svc"]) == UNKNOWN
    assert MAP.resolve_many(["Shipping"]) == UNKNOWN
    assert MAP.resolve_many([]) == UNKNOWN


@pytest.mark.parametrize(
    "text",
    ["Ödemede sorun var", "ödemeyi tamamlayamadım", "ÖDEME ALINMADI", "İade gelmedi"],
)
def test_find_in_text_catches_turkish_suffixes(text):
    assert MAP.find_in_text(text) == "payment"


def test_longer_match_wins_over_contained_shorter_match():
    # "Ödeme API" hem "ödeme" hem "API" içerir; tek varlık (payment) sayılmalı.
    assert MAP.find_in_text("Ödeme API yanıt vermiyor") == "payment"


def test_alias_must_start_at_a_word_boundary():
    assert MAP.find_in_text("kapiden içeri") == UNKNOWN  # "api" kelime ortasında


def test_ambiguous_text_is_unknown():
    assert MAP.find_in_text("Ödemede sorun var ve giriş de yapamıyorum") == UNKNOWN


def test_text_without_aliases_is_unknown():
    assert MAP.find_in_text("Uygulama çok yavaş") == UNKNOWN
    assert MAP.find_in_text("", "") == UNKNOWN


def test_alias_claimed_by_two_entities_is_rejected():
    with pytest.raises(ValueError, match="claimed by both"):
        EntityMap.from_mapping({"payment": ["Ödeme"], "billing": ["ODEME"]})


@pytest.mark.parametrize("name", ["Payment", "1pay", "unknown", "pay-ment"])
def test_invalid_entity_names_are_rejected(name):
    with pytest.raises(ValueError, match="Invalid entity name"):
        EntityMap.from_mapping({name: []})


def test_alias_empty_after_folding_is_rejected():
    with pytest.raises(ValueError, match="empty after folding"):
        EntityMap.from_mapping({"payment": ["---"]})


def test_default_file_loads(entities):
    assert entities.resolve("payment-svc") == "payment"
    assert entities.resolve("db-primary") == "database"
    assert entities.resolve("Payment API") == "payment"


def test_custom_file_with_bad_shape_is_rejected(tmp_path):
    path = tmp_path / "entities.toml"
    path.write_text('payment = "payment-svc"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="list of strings"):
        EntityMap.load(path)
