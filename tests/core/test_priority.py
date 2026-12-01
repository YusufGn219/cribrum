"""Öncelik kuralları: tür tablosu, ifade ve varlık tabanı, model türünün sınırı."""

from dataclasses import dataclass

import pytest

from cribrum.core.priority import KNOWN_KINDS, PriorityRules, kind_priority


@dataclass(frozen=True)
class Fact:
    kind: str = "unknown"
    entity: str = "unknown"
    title: str = "başlık"
    body: str = ""


@pytest.fixture(scope="module")
def rules() -> PriorityRules:
    return PriorityRules.load()


def assess(rules, *facts, **options) -> tuple[str, str] | None:
    result = rules.assess(facts, **options)
    return None if result is None else (result.priority, result.source)


@pytest.mark.parametrize(
    ("kind", "ordinary", "critical"),
    [
        ("outage", "acil", "acil"),
        ("degradation", "mudahale", "acil"),
        ("error", "mudahale", "acil"),
        ("complaint", "izle", "mudahale"),
        ("warning", "izle", "izle"),
        ("maintenance", "bilgi", "bilgi"),
        ("info", "bilgi", "bilgi"),
    ],
)
def test_kind_table(rules, kind, ordinary, critical):
    assert assess(rules, Fact(kind, "api")) == (ordinary, "kind")
    for entity in ("payment", "database"):
        assert assess(rules, Fact(kind, entity)) == (critical, "kind")


def test_table_covers_every_known_kind():
    for kind in KNOWN_KINDS:
        kind_priority(kind, "unknown", 0)
    with pytest.raises(ValueError):
        kind_priority("unknown", "unknown", 0)


def test_three_complaints_are_intervention(rules):
    assert assess(rules, *[Fact("complaint")] * 2) == ("izle", "kind")
    assert assess(rules, *[Fact("complaint")] * 3) == ("mudahale", "kind")


def test_highest_signal_wins(rules):
    assert assess(rules, Fact("info"), Fact("outage"), Fact("warning")) == ("acil", "kind")


@pytest.mark.parametrize(
    "text",
    [
        "disk dolu",
        "DİSK DOLDU",
        "Disk dolmuştu",
        "db-primary: no space left on device",
        "Disk full",
        "x509: certificate has expired",
        "certificate expired",
        "Sertifikanın süresi doldu",
        "SSL sertifikasının süresi dolmuş",
    ],
)
def test_urgent_phrases_in_title_or_body(rules, text):
    assert assess(rules, Fact("warning", title=text)) == ("acil", "phrase")
    assert assess(rules, Fact("warning", body=text)) == ("acil", "phrase")


@pytest.mark.parametrize(
    "text",
    ["disk doluluk oranı %60", "sertifikanın süresi dolacak", "failover tamamlandı"],
)
def test_similar_words_are_not_phrases(rules, text):
    assert rules.phrase_priority(text) is None


def test_phrase_only_raises(rules):
    assert assess(rules, Fact("complaint", title="Ödeme başarısız")) == ("mudahale", "phrase")
    assert assess(rules, Fact("outage", title="ödeme başarısız")) == ("acil", "kind")
    # Aynı düzeyi tablo da veriyorsa kaynak tablodur.
    assert assess(rules, Fact("error", title="job failed")) == ("mudahale", "kind")


@pytest.mark.parametrize("kind", ["maintenance", "info"])
def test_phrase_is_ignored_for_maintenance_and_info(rules, kind):
    assert assess(rules, Fact(kind, title="disk full, başarısız")) == ("bilgi", "kind")


@pytest.mark.parametrize("model_kind", [None, *KNOWN_KINDS])
def test_model_kind_has_no_role_for_known_signals(rules, model_kind):
    facts = (Fact("warning", "payment"), Fact("complaint"))

    assert assess(rules, *facts, model_kinds=[model_kind] * 2) == ("izle", "kind")


def test_unknown_signal_takes_the_model_kind(rules):
    assert assess(rules, Fact()) is None
    assert assess(rules, Fact(), model_kinds=["outage"]) == ("acil", "model_kind")
    assert assess(rules, Fact("tanimsiz"), model_kinds=["error"]) == ("mudahale", "model_kind")
    assert assess(rules, *[Fact()] * 3, model_kinds=["complaint"] * 3) == (
        "mudahale",
        "model_kind",
    )


def test_each_model_kind_applies_only_to_its_own_signal(rules):
    facts = (Fact(title="a"), Fact(title="b"))

    result = rules.assess(facts, model_kinds=["info", "outage"])

    assert (result.priority, result.source, result.top) == ("acil", "model_kind", (1,))
    # Model şikâyet dediği türü bilinmeyen sinyaller şikâyet sayısına girer, diğerleri girmez.
    two = (Fact("complaint"), Fact(), Fact())
    assert assess(rules, *two, model_kinds=[None, "complaint", "info"]) == ("izle", "kind")
    assert assess(rules, *two, model_kinds=[None, "complaint", "complaint"]) == (
        "mudahale",
        "kind",
    )


def test_unknown_signal_without_a_model_kind_is_at_least_watch(rules):
    facts = (Fact("info"), Fact())

    # Model türleri kullanılıyor ama bu sinyal isteme giremedi: sessizce yok sayılmaz.
    assert assess(rules, *facts, model_kinds=[None, None]) == ("izle", "unprompted")
    # Model türleri kullanılmıyorsa (çağrı yok ya da yanıt reddedildi) taban yok.
    assert assess(rules, *facts) == ("bilgi", "kind")
    # Daha yüksek kural varsa o yazılır; varlık tabanı da sürer.
    assert assess(rules, Fact(entity="payment"), model_kinds=[None]) == ("mudahale", "entity")


def test_top_lists_every_signal_at_the_incident_level(rules):
    facts = (Fact("outage"), Fact("info"), Fact("warning", title="disk full"))

    assert rules.assess(facts).top == (0, 2)
    assert rules.assess(facts).top_by_code == (0, 2)


def test_top_by_code_leaves_out_urgency_that_only_the_model_gave(rules):
    facts = (Fact(), Fact("outage"), Fact(title="disk full"))

    result = rules.assess(facts, model_kinds=["outage", None, "outage"])

    # İfade tabanı da acil diyorsa model türü kod kanıtını silmez.
    assert (result.top, result.top_by_code) == ((0, 1, 2), (1, 2))


@pytest.mark.parametrize("model_kind", ["info", "maintenance"])
def test_model_kind_never_goes_below_watch(rules, model_kind):
    assert assess(rules, Fact(), model_kinds=[model_kind]) == ("izle", "model_kind")
    # Bilinen "bilgi" sinyali yanında da en yüksek kural geçerli.
    for known in ("info", "maintenance"):
        assert assess(rules, Fact(known), Fact(), model_kinds=[None, model_kind]) == (
            "izle",
            "model_kind",
        )
        # Türü kaynaktan bilinen sinyal tek başına bilgi kalır.
        assert assess(rules, Fact(known), model_kinds=[model_kind]) == ("bilgi", "kind")


@pytest.mark.parametrize("model_kind", [None, "info", "maintenance", "warning"])
def test_model_cannot_go_below_the_phrase_or_entity_floor(rules, model_kind):
    kinds = [model_kind]
    assert assess(rules, Fact(title="disk full"), model_kinds=kinds) == ("acil", "phrase")
    assert assess(rules, Fact(entity="payment"), model_kinds=kinds) == ("mudahale", "entity")


@pytest.mark.parametrize("model_kinds", [["unknown"], ["acil"], [None, None]])
def test_invalid_model_kinds_are_rejected(rules, model_kinds):
    with pytest.raises(ValueError):
        rules.assess([Fact()], model_kinds=model_kinds)


@pytest.mark.parametrize(
    "phrases",
    [{"yuksek": ["a"]}, {"acil": []}, {"acil": "a"}, {"acil": [""]}, {"acil": ["a*b"]}],
)
def test_invalid_phrase_file_is_rejected(phrases):
    with pytest.raises(ValueError):
        PriorityRules(phrases)


def test_model_urgent_only_raises_and_is_not_a_code_rule(rules):
    complaint = (Fact("complaint"),)

    raised = rules.assess(complaint, model_urgent=[True])
    assert (raised.priority, raised.source) == ("acil", "model_urgent")
    # Kanıt denetimi bunu kod kuralı saymaz.
    assert (raised.top, raised.top_by_code) == ((0,), ())
    # "Değil" demek hiçbir kuralı düşürmez.
    assert assess(rules, Fact("outage"), model_urgent=[False]) == ("acil", "kind")
    assert assess(rules, *complaint, model_urgent=[False]) == ("izle", "kind")


def test_code_rule_wins_over_model_urgent_at_the_same_level(rules):
    result = rules.assess((Fact("outage"),), model_urgent=[True])

    assert (result.source, result.top_by_code) == ("kind", (0,))
    # Türü model söylüyorsa açık acil yargısı yazılır; o da kod kuralı değildir.
    result = rules.assess((Fact(),), model_kinds=["outage"], model_urgent=[True])
    assert (result.source, result.top_by_code) == ("model_urgent", ())


def test_model_urgent_needs_one_entry_per_signal(rules):
    with pytest.raises(ValueError, match="one entry per signal"):
        rules.assess((Fact(),), model_urgent=[])
