"""Paket prosedürleri: veri dosyaları ve elle yazılmış örnek sorgularla arama.

Sorgular prosedürleri yazan tarafından yazıldı; ölçüm bu yüzden iyimserdir.
"""

import pytest

from cribrum.core.runbooks import RunbookIndex
from cribrum.packs import PACK_NAMES, load_pack

# (sorgu, beklenen madde)
QUERIES = {
    "saas": [
        ("ödemelerde sorun var, kartımdan çekim yapılamadı", "SAAS-01"),
        ("ödeme sağlayıcısı yanıt vermiyor siparişler takılıyor", "SAAS-01"),
        ("veritabanına bağlanamıyoruz, sorgular zaman aşımına düşüyor", "SAAS-02"),
        ("bağlantı havuzumuz tükenmiş görünüyor", "SAAS-02"),
        ("sertifikamızın süresi dolmuş, tarayıcılar uyarı veriyor", "SAAS-03"),
        ("https ile girince güvenli değil diyor", "SAAS-03"),
        ("sunucudaki disk dolmuş, loglar yazılamıyor", "SAAS-04"),
        ("diskte yer kalmadığı için yedekleme yarım kaldı", "SAAS-04"),
        ("kuyruk birikti, işler saatlerdir bekliyor", "SAAS-05"),
        ("worker'lar yetişemiyor, arka plandaki işlerde gecikme var", "SAAS-05"),
        ("harita servisinin API'si 503 döndürüyor", "SAAS-06"),
        ("dış entegrasyonda istek sınırına takıldık", "SAAS-06"),
        ("kullanıcılarımız hesaplarına giremiyor", "SAAS-07"),
        ("şifremi sıfırlayamıyorum, bağlantı açılmıyor", "SAAS-07"),
        ("doğrulama e-postaları kullanıcılara gitmiyor", "SAAS-08"),
        ("bildirimler telefona geç geliyor", "SAAS-08"),
        ("bir müşteriden iade isteyen şikâyet geldi", "SAAS-09"),
        ("destek formuna kızgın bir geri bildirim yazılmış", "SAAS-09"),
        ("güncellemeden sonra her yer hata veriyor", "SAAS-10"),
        ("yeni sürümü yayınladık, sayfalar açılmaz oldu", "SAAS-10"),
    ],
    "efatura": [
        ("SMS kodu telefonuma gelmediği için faturayı imzalayamıyorum", "EF-01"),
        ("onaylama sırasında kodu kabul etmiyor", "EF-01"),
        ("fatura oluştururken zorunlu alanlar hatası alıyorum", "EF-02"),
        ("createDraftInvoice çağrısında KDV tutarı reddediliyor", "EF-02"),
        ("token alırken girişte hata veriyor", "EF-03"),
        ("oturumun süresi doldu, clientIP uyuşmuyor diyor", "EF-03"),
        ("dispatch isimleri değişmiş, eski komutlar çalışmıyor", "EF-04"),
        ("endpoint artık 404 dönüyor", "EF-04"),
        ("geçen ayın faturalarını listeleyemiyorum", "EF-05"),
        ("faturanın PDF'ini nereden indirebilirim", "EF-05"),
        ("bu kütüphaneyle iptal işlemi nasıl yapılır", "EF-06"),
        ("kurulum için örnek kodunuz var mı", "EF-06"),
    ],
}

# Hiçbir pakette karşılığı olmayan metinler.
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
    "the quick brown fox jumps over the lazy dog",
    "asdf qwerty zxcv",
    "12345 67890",
]


@pytest.fixture(scope="module", params=PACK_NAMES)
def pack_name(request) -> str:
    return request.param


def test_pack_names():
    assert PACK_NAMES == ("saas", "efatura", "fleet")


def test_pack_sizes_and_permanent_ids():
    ids = {name: [r.id for r in load_pack(name).runbooks] for name in PACK_NAMES}

    assert ids["saas"] == [f"SAAS-{n:02d}" for n in range(1, 11)]
    assert ids["efatura"] == [f"EF-{n:02d}" for n in range(1, 7)]
    assert ids["fleet"] == [f"FLT-{n:02d}" for n in range(1, 7)]


def test_pack_is_labelled_synthetic(pack_name):
    assert "sentetik" in load_pack(pack_name).notice


def test_efatura_is_not_presented_as_official():
    assert "resmî süreç bilgisi değildir" in load_pack("efatura").notice


def test_runbooks_stay_short(pack_name):
    # Kart boyu kaba bir tavanla sınırlı kalır. Tavan 600'dü (istem bağlamı için); istem artık
    # yalnız kart kimliği ve başlığını gösterdiği için 900'e çıkarıldı. Filo kartlarına gündelik
    # anlatım belirtileri eklendi (2026-12-02).
    for runbook in load_pack(pack_name).runbooks:
        length = len(runbook.title) + sum(map(len, runbook.symptoms)) + len(runbook.action)
        assert length <= 900, runbook.id


def test_unknown_pack_is_rejected():
    with pytest.raises(ValueError, match="Unknown pack"):
        load_pack("nope")


@pytest.mark.parametrize(
    ("name", "query", "expected"),
    [(name, query, expected) for name, rows in QUERIES.items() for query, expected in rows],
)
def test_expected_runbook_is_in_the_top_three(name, query, expected):
    result = RunbookIndex(load_pack(name)).search(query)

    assert expected in [match.runbook.id for match in result.matches]


@pytest.mark.parametrize("query", UNRELATED)
def test_unrelated_text_has_no_procedure(pack_name, query):
    result = RunbookIndex(load_pack(pack_name)).search(query)

    assert result.matches == ()
