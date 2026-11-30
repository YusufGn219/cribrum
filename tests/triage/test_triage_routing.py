"""Paket belirleme: kaynak etiketi, kelime ve puan, belirsizlik, aday kartlar."""

from datetime import UTC, datetime

import pytest

from cribrum.core.runbooks import RunbookError, RunbookIndex, RunbookPack, parse_runbooks
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.store import IncidentSignal
from cribrum.triage import PackRouter
from cribrum.triage.routing import segments

T0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
APP_LOG = "synthetic-app_log"
EFATURA = "github:furkankadioglu/efatura"
UNRELATED = [
    "yarın öğle yemeğinde ne yiyelim",
    "ofisteki klima çok soğuk üflüyor",
    "hafta sonu hava nasıl olacak",
    "toplantı odasındaki sandalyeler kırık",
    "yıllık izin günlerimi öğrenmek istiyorum",
    "otoparkta yer bulamadım",
    "kahve makinesi yine bozuldu",
    "yeni gelen arkadaşa hoş geldin diyelim",
    "maç dün akşam berabere bitti",
    "bitkileri sulamayı unutmayın",
    "servis aracı bu sabah geç kaldı",
    "kedim için veteriner arıyorum",
]


def signal(title: str, body: str = "", source_id: str = "other", number: int = 0):
    return IncidentSignal(
        f"{number:064x}", source_id, "app_log", "error", "unknown", T0, title, body
    )


@pytest.fixture(scope="module")
def router() -> PackRouter:
    return PackRouter({name: load_pack(name) for name in PACK_NAMES})


def test_every_pack_declares_sources_and_keywords():
    for name in PACK_NAMES:
        pack = load_pack(name)
        assert pack.source_ids and pack.keywords
    words = {w.rstrip("*") for name in PACK_NAMES for w in load_pack(name).keywords}
    assert not words & {"ödeme", "sms", "giriş", "oturum", "hata", "token", "api", "sunucu"}


def test_known_source_decides_even_against_the_words(router):
    routing = router.route([signal("Fatura imzalanamıyor, SMS kodu gelmiyor", source_id=APP_LOG)])

    assert (routing.method, routing.pack) == ("source", "saas")
    assert routing.scores["efatura"] >= 1


def test_one_known_source_is_enough(router):
    routing = router.route(
        [signal("disk doldu", number=1), signal("bir şey oldu", source_id=EFATURA, number=2)]
    )

    assert (routing.method, routing.pack) == ("source", "efatura")


def test_sources_of_different_packs_are_ambiguous(router):
    routing = router.route(
        [signal("a", source_id=APP_LOG, number=1), signal("b", source_id=EFATURA, number=2)]
    )

    assert (routing.method, routing.pack, routing.candidates) == ("ambiguous", None, ())


def test_source_labels_can_be_ignored(router):
    routing = router.route(
        [signal("e-Arşiv fatura imzalanamıyor, SMS kodu gelmiyor", source_id=APP_LOG)],
        use_source_labels=False,
    )

    assert (routing.method, routing.pack) == ("keywords", "efatura")


def test_forced_pack_wins(router):
    routing = router.route([signal("fatura", source_id=EFATURA)], forced="saas")

    assert (routing.method, routing.pack) == ("forced", "saas")
    with pytest.raises(ValueError, match="unknown pack"):
        router.route([signal("x")], forced="nope")


@pytest.mark.parametrize(
    ("title", "pack"),
    [
        ("Veritabanına bağlanamıyoruz, sorgular zaman aşımına uğruyor", "saas"),
        ("GİB'e token alınamıyor, giriş başarısız", "efatura"),
        ("Faturayı onaylarken SMS doğrulama kodu gelmiyor", "efatura"),
    ],
)
def test_distinctive_words_and_score_choose_the_pack(router, title, pack):
    routing = router.route([signal(title)])

    assert (routing.method, routing.pack) == ("keywords", pack)
    assert routing.candidates


def test_words_of_both_packs_with_close_scores_are_ambiguous():
    router = PackRouter({"a": _pack("elma", "ortak"), "b": _pack("armut", "ortak")})

    routing = router.route([signal("elma armut ortak")])

    assert (routing.method, routing.pack) == ("ambiguous", None)


def test_no_word_and_close_scores_are_ambiguous():
    router = PackRouter({"a": _pack("elma", "ortak"), "b": _pack("armut", "ortak")})

    assert router.route([signal("ortak")]).method == "ambiguous"


def test_word_for_one_pack_but_score_for_the_other_is_ambiguous():
    router = PackRouter({"a": _pack("elma", "birinci"), "b": _pack("armut", "ikinci")})

    assert router.route([signal("elma"), signal("ikinci", number=1)]).method == "keywords"
    # "elmas" kelimesi a'nın ayırt edicisi (elma*), ama a'da aranan hiçbir kelime geçmiyor.
    strict = PackRouter(
        {"a": _pack("kiraz", "birinci", keyword="elma*"), "b": _pack("armut", "ikinci")}
    )
    assert strict.route([signal("elmas ikinci")]).method == "ambiguous"


def test_unrelated_text_matches_no_pack(router):
    routing = router.route([signal("yarın öğle yemeğinde ne yiyelim")])

    assert (routing.method, routing.pack, routing.candidates) == ("none", None, ())


def test_long_unrelated_body_does_not_cross_the_threshold(router):
    body = " ".join(f"{sentence}." for sentence in UNRELATED)

    assert router.route([signal("genel notlar", body)]).method == "none"
    # Aynı metin tek sorgu olarak eşiği aşardı: parça parça aramanın nedeni.
    assert any(RunbookIndex(load_pack(n)).search(body).matches for n in PACK_NAMES)


def test_segments_are_bounded():
    parts = segments(signal("başlık", "kelime " * 2000 + "x" * 5000))

    assert parts[0] == "başlık"
    assert all(len(part) <= 200 for part in parts)
    assert sum(map(len, parts)) <= 600


def test_candidates_are_the_best_three_across_signals(router):
    routing = router.route(
        [
            signal("disk dolmuş, no space left on device", source_id=APP_LOG, number=1),
            signal("veritabanı bağlantı reddediliyor", source_id=APP_LOG, number=2),
            signal("ssl sertifikası dolmuş", source_id=APP_LOG, number=3),
            signal("kuyrukta bekleyen iş sayısı artıyor", source_id=APP_LOG, number=4),
        ]
    )

    scores = [m.score for m in routing.candidates]
    assert len(routing.candidates) == 3 and scores == sorted(scores, reverse=True)


def test_a_source_id_cannot_belong_to_two_packs():
    pack = _pack("elma", "ortak", source_id="s")

    with pytest.raises(ValueError, match="claimed by both"):
        PackRouter({"a": pack, "b": pack})


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("source_ids = []", "non-empty list"),
        ('source_ids = ["a", "a"]', "duplicate"),
        ('keywords = [""]', "keywords entry"),
        ('keywords = ["a*b"]', "only at the end"),
        ('keywords = ["*"]', "only at the end"),
        ('keyword = ["a"]', "unknown field"),
    ],
)
def test_invalid_routing_fields_are_rejected(line, message):
    text = f'notice="n"\nmin_score=1\n{line}\n[[runbook]]\nid="AB-01"\ntitle="t"\n'
    text += 'symptoms=["s"]\naction="a"\n'

    with pytest.raises(RunbookError, match=message):
        parse_runbooks(text.encode("utf-8"))


def _pack(word: str, other: str, *, keyword: str | None = None, source_id: str | None = None):
    text = f'notice="n"\nmin_score=0.1\nkeywords=["{keyword or word}"]\n'
    if source_id:
        text += f'source_ids=["{source_id}"]\n'
    text += f'[[runbook]]\nid="AB-01"\ntitle="{word}"\nsymptoms=["{other}"]\naction="a"\n'
    pack = parse_runbooks(text.encode("utf-8"))
    assert isinstance(pack, RunbookPack)
    return pack
