# Cribrum

*English version (the source of this translation): [README.md](README.md)*

Cribrum (Latince "elek"), dağınık operasyonel sinyalleri (uygulama logları, durum sayfaları,
destek formları, issue takipçileri, araç telemetrisi) tek ortak şemaya çevirir, olaylar halinde
gruplar ve her olay için bir **öncelik** ile bir **prosedür kartı** önerir; her adım ölçülür.

Küçük bir referans uygulamadır, ürün değildir. Amaç, bir dil modelini operasyon akışına **karar
vermesine izin vermeden** nasıl koyacağınızı ve bunu dürüstçe nasıl ölçeceğinizi göstermektir.

> **Önce bunu okuyun.** Aşağıdaki her sayı *yapay zekânın yazdığı etiketlerle uyumdur*, insan
> doğrusuna göre doğruluk değildir. Bu depoda insan etiketi yoktur. Sentetik veri göründüğü her
> yerde sentetik olarak etiketlidir.

## İlke: model metni anlar, kararı kod verir

| Karar | Kim verir |
|---|---|
| Öncelik (`bilgi`, `izle`, `mudahale`, `acil`) | **Kod**: sinyal türü üzerinden bir tablo, kısa bir ifade listesi (disk doldu, sertifika süresi doldu) ve kritik varlıklar |
| Hangi prosedür kartı uyar | Model, ama yalnız anahtar kelime aramasının (BM25) zaten bulduğu adaylar arasından ve yalnız kart kimliği ile başlığına bakarak |
| Önerilen eylem metni | **Kod**: seçilen karttan kopyalanır, modelden asla gelmez |
| Kaynağın türünü söylemediği sinyalin türü (kesinti, hata, şikâyet...) | Model, ama asla `izle`'nin altında: sistem türü bilinmeyen sinyale "bilgi" diyemez |
| "Kullanıcının yazdığı bu sinyal şimdi acil mi?" | Model evet diyebilir. Olayı acil yapan şey bu evet ise kod önceliği `acil`'e yükseltir ve olayı insana gönderir (neden `model_urgent`). Bir kod kuralı zaten acil diyorsa bunun yerine aşağıdaki kanıt kuralı işler |
| Modelin uydurduğu kart ya da sinyal, ya da biçimlendiremediği yanıt | Nedeni yazılarak insana yükseltilir, sessizce kabul edilmez |

Modelin geçerli adaylar arasından **yanlış** seçtiği kart yakalanmaz: operatöre öneri olarak
gösterilir (aşağıdaki kart doğruluğu sayıları bunun ne sıklıkta olduğunu ölçer).

Kodda ve testlerde güvence altına alınanlar:

- Sinyal metni güvenilmez veridir. İstemde sınırlandırılmış bir bloğa konur, denetim karakterleri
  atılır, `<` ve `>` kaçışlanır; böylece sinyal istemin yapısını taklit edemez. Bu, enjeksiyonu
  **zararsız yapmaz**: metin yine modelin yanıtları (kart, tür, acil) üzerinden sonucu
  yönlendirebilir ve metne eklenen kelimeler bir ifade kuralını tetikleyebilir. Kodun güvence
  verdiği şey, modelin önceliği kod kurallarının verdiğinin altına indirememesi ve modelin acil
  yanıtından gelen yükseltmenin insana gitmesidir. Sentetik kümede kart yönlendirme saldırıları
  yerel modelde 4 denemenin 2'sinde tuttu.
- Yalnız kullanıcı yazısından gelen acil öncelik ("her şey çöktü" yazan bir form) yakında bir
  makine raporu ister, yoksa olay *doğrulanmamış acil* diye insana yükseltilir. Kanıt yokluğundan
  acil düşürülmez, bir kişiye gönderilir.
- Modelin uydurduğu kart, uydurduğu sinyal kimliği ya da ayrıştırılamayan yanıt olayı yükseltir
  (`unknown_runbook`, `unknown_signal`, `invalid_output`).
- Saklanan her sonuç önceliğin nereden geldiğini yazar (`kind`, `phrase`, `entity`,
  `model_urgent`, `model_kind`, `unprompted`); yanlış bir öncelik izlenebilir.

## Hızlı deneme (veritabanı ve model yok)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 1. Bir paketin örnek prosedürlerinde ara (BM25, model gerekmez).
#    Örnek kartlar Türkçe yazılmıştır.
cribrum runbooks search --pack fleet "araç yolda kaldı dörtlüler yanıyor"

# 2. Bir ham kaydı ortak şemada sinyale çevir
python - <<'EOF'
from datetime import datetime, UTC
from cribrum.adapters import default_adapters
from cribrum.core.adapter import normalize
from cribrum.core.schema import RawRecord

raw = RawRecord(
    source_id="demo",
    content='{"ts":"2026-12-01T08:00:00+03:00","vehicle_id":"AV-1","subsystem":"brakes",'
            '"event":"brake_fault","message":"Brake pressure lost on the front axle","level":"ERROR"}',
    received_at=datetime.now(UTC),
)
result = normalize(raw, default_adapters())
print(result.adapter, result.signal.kind, result.signal.entity, result.signal.title)
EOF
```

İlk komut en iyi eşleşen kartları (en çok üç) puanları ve önerilen eylemleriyle yazar: burada
`FLT-03`, "güvenli duruş: araç yolda durdu". Hiçbir kartın eşleşmediği metin "prosedür yok"
yazdırır.

İkinci komut `vehicle_telemetry outage brakes AV-1 brakes: Brake pressure lost on the front axle`
yazar: telemetri adaptörü kaydı okur, alt sistemi tanır ve fren alt sisteminde bir `ERROR` aracın
ana işini yapamaması demek olduğundan ona `outage` türünü verir; öncelik tablosu bunu `acil` yapar.

## Tam akış

```
ham kayıt --> adaptör (tanı, çevir) --> sinyal --> depo (Postgres) --> olay gruplama
                                                                           |
   öncelik (kod) <-- aday kartlar (BM25) <-- paket yönlendirme <----------+
        |                     |
        |                     +--> model bir kart seçer (ve kullanıcı yazısı için "acil mi?" yanıtlar)
        +--> sonuç: öncelik, kart, eylem, yükseltme nedeni, önceliğin kaynağı
```

Gereksinimler: Python 3.11+, Docker (Postgres için) ve OpenAI uyumlu bir model sunucusu.
Varsayılan ayarlar `localhost:8000`'de yerel bir vLLM sunucusu bekler; `CRIBRUM_*` ortam
değişkenleri için `src/cribrum/config.py` dosyasına bakın.

```bash
docker compose --profile dev up -d db-dev      # geliştirme ve testler için Postgres
cribrum db migrate                             # şemayı uygula
cribrum llm check                              # model sunucusuna ulaşılıyor mu?
cribrum ingest --source-id demo DOSYA.jsonl    # bir dosyayı yükle ve grupla (.json, .jsonl, .csv)
cribrum triage                                 # bekleyen olaylar için öncelik ve kart öner
cribrum feedback list                          # onay ya da düzeltme bekleyen sonuçlar
cribrum worker                                 # ya da hepsini bir giriş klasöründen sürekli çalıştır
```

Adaptörlerin okuyamadığı ham kayıtlar nedeniyle karantinaya alınır, hiçbir kayıt atılmaz. Bir yedek,
okunamayan kaydın yalnız başlık satırını seçmesi için modele sorabilir; çıktısı asla tür olarak
güvenilmez.

## Prosedür paketleri ve adaptörler

**Paket** küçük bir TOML dosyasıdır: kartlar (kimlik, başlık, belirtiler, eylem), bir puan eşiği ve
paketin sahip olduğu kaynak etiketleri. Bütün paketler örnektir.

| Paket | Kart | Not |
|---|---|---|
| `saas` | 10 | Genel web hizmeti operasyonu. Sentetik. |
| `efatura` | 6 | Açık kaynak bir e-fatura istemci kütüphanesinin herkese açık issue'ları için. Resmî süreç bilgisi değildir. |
| `fleet` | 6 | Hayali bir otonom araç filosu, 15 örnek sinyalle. **Sentetik**, hiçbir gerçek operatörün prosedürü değildir. |

Adaptörler: `status_page`, `app_log`, `support_form`, `issue_tracker` ve filo için
`vehicle_telemetry`, `depot_report` ve `fleet_support_form`.

**Genişletilebilirlik asıl noktadır.** Filo sonradan eklendi: iki yeni adaptör, bir kaynak
etiketine bağlı bir adaptör, bir paket ve ayrı bir varlık takma adı dosyası. Bir test çekirdek
paketin (`src/cribrum/core`) filo bilgisi içermediğini denetler, ama yalnız `fleet`,
`depot_report` ve `vehicle_telemetry` kelimelerini arar. İki şey o kadar temiz olmadı:

- Çekirdeğin makine raporu kaynak türü listesi bir yeni ad (`vehicle_telemetry`) öğrenmek zorunda
  kaldı; test buna yalnız o dosyada izin verir.
- Bu sırada çekirdek paketin dışında üç genel değişiklik yapıldı: kart bulunamayınca triyaj yalnız
  "acil mi?" diye sorabiliyor (şema göçü 009), adaptörler bu soruya eklenen bir `urgent_note`
  taşıyabiliyor ve testteki kart boyu tavanı 600'den 900 karaktere çıkarıldı.

## Ölçümler

Yöntem: kör Claude alt ajanları (Sonnet) kartları görmeden sınav dosyalarını yazdı, başka kör alt
ajanlar dışa verilen istemleri yanıtladı ve yanıtlar aynı koddan geçirilerek yeniden oynatıldı
(`python -m cribrum.evaluation cases-prompts`, `cases-replay`, `cases-score`). Ürünün kendisi
Claude API'si çağırmaz; kullandığı model yereldir ve **filo ile kör sınavlarda ölçülmedi**. Her
kayıt tek bir olay olarak puanlanır, yani gruplama ve başka olaylarda bulunan kanıt ölçülmez. Bu
koşuların yanıt dosyaları depoda saklanmaz; sayılar yeniden ölçülebilir ama bayt bayt yeniden
oynatılamaz.

### Filo (36'şar kayıtlık üç sınav, yapay zekâ yazdı ve etiketledi, her birinde 24 olağan kayıt)

| Ölçü | İlk koşu | Kart ve adaptör çalışmasından sonra (sınav 1 / 2 / 3) |
|---|---|---|
| Doğru kart | 12/20 | 17/20, 16/20, **16/20** |
| Kaçan acil | 2/6 ve 2/8 | 1/6, 1/8, **0/7** |
| Aday kartı olmayan kayıt (insana gitti) | 18/36 | 12 ile 13/36 |

Sınav 3 bir kez, görüldükten sonra hiçbir şey ayarlanmadan puanlandı; sınav 1 ve 2 hata aramak için
kullanıldı. Adaptör "acil ipucu" sınav 2'de ölçüldü (aynı istemler ipuçlu ve ipucusuz): **yardımcı
olmadı**. Öncelik uyumu ipuçlu 14/24, ipucusuz 16/24 oldu ve yanlışlıkla acil sayılan kayıtlar 1'den
3'e çıktı. Neden depo raporu ipucundaki bir cümleydi; cümle yeniden yazıldı ve **yeniden
ölçülmedi**; destek formu ipucunun etkisi görülmedi. "Yayaya çarptı galiba" gibi bir kullanıcı
yazısı ipucu olmadan da acil işaretlenir.

### Gerçek veri (açık kaynak bir e-fatura istemcisinin 50 herkese açık issue'su, yapay etiket)

| Öncelik uyumu | Yerel model (Qwen 2B) | Claude Sonnet | Acil düzeltmesinden sonra Claude Sonnet | Sabit tahmin |
|---|---|---|---|---|
| ChatGPT etiketleri | 16/50 | 18/50 | 17/50 | 27/50 |
| Claude Opus etiketleri | 16/50 | 18/50 | 20/50 | 23/50 |

ChatGPT etiketleriyle kart uyumu: 28/49 (yerel), 30/49 (Claude). İki yapay etiketleyici birbiriyle
öncelikte 42/50, kartta 43/50 uyuşuyor. Yalnız anahtar kelime araması 28/49 kart bulur ve doğru kart
33/49'da adaylar arasındadır. Acil düzeltmesinden sonra ChatGPT etiketlerine göre yanlışlıkla acil
sayılanlar 2'den 4'e, Opus etiketlerine göre kaçan acil 2/4'ten 1/4'e değişti. Bu sayılar
düşüktür ve olduğu gibi raporlanır: öncelik tasarım gereği düşüktür (türü bilinmeyen kaynağa
"bilgi" denemez, oysa 50 etiketin 21'i "bilgi") ve kart araması darboğazdır. Claude koşusu 43
istemi tek bağlamda yanıtladı, JSON şeması sunucuda zorlanmadı ve bir API üzerinden
tekrarlanamaz. Bu koşular filo çalışmasından öncedir ve ondan sonra yeniden koşulmadı.

### Kör bir sınavda "acil" açığı

30 kayıtlık ayrı bir kör sınavda (11 acil kayıt, 3'ü makine kaynaklı), model acil işaretleyebilince
(her zaman insana yönlendirilerek) kaçan acil kayıtlar 8/11'den 2/11'e düştü; yanıtlayan Claude
Sonnet'ti. Bedeli: *doğrulanmamış acil* diye yükseltilen olaylar o sınavda 1'den 7'ye, 60 kayıtlık
sentetik kümede 3'ten 13'e çıktı.

## Bilinen sınırlar

- İnsan etiketi yoktur. Yapay etiketleyiciyle uyum doğruluk değildir.
- Sınav yazarları ve yanıtlayıcıların hepsi tek bir model ailesindendir ve sınavlar küçüktür: bir
  ya da iki kayıtlık fark gürültüdür.
- Filo ve kör sınavları ürünün yerel modeliyle değil Claude Sonnet ile yanıtlandı.
- Her kayıt tek olay olarak puanlanır: gruplama ve olaylar arası kanıt ölçülmez.
- Olaylar dedup anahtarına ve 15 dakika içindeki aynı varlığa göre gruplanır. `vehicle_id` bir
  gruplama anahtarı değildir; aynı araca ait telemetri satırı, depo raporu ve yolcu şikâyeti çoğu
  zaman ayrı olay olarak kalır.
- Şikâyet türündeki sinyaller kuralla `izle`'ye eşlenir; bu yüzden sentetik sınavlardaki bazı
  `mudahale` kayıtları `izle` çıkar.
- Geçerli adaylar arasındaki yanlış bir kart öneri olarak gösterilir, yükseltilmez.
- Prosedür kartları bir alan uzmanınca doğrulanmadı. Filo kartlarını ve örneklerini bir yapay zekâ
  yazdı.
- Akış geliştirme veritabanında denendi. Son şema göçü yalnız test veritabanında koştu.
- Gündelik metinde anahtar kelime araması darboğazdır.

## Depo yapısı

```
src/cribrum/
  adapters/    kaynak biçimi başına bir modül ve filo destek formu adaptörü
  core/        şema, adaptör arayüzü, öncelik kuralları, kanıt kuralı, BM25, prosedür dizini
  packs/       saas, efatura, fleet (kartlar; filo paketinde ayrıca örnek sinyaller)
  triage/      paket yönlendirme, istem, yanıt ayrıştırma, triyaj koşusu
  grouping/    olay gruplama
  ingest/      dosya yükleme ve bölme, yeniden işleme (okunamayan kayıtlar karantinaya gider)
  store/       Postgres deposu ve 001-009 göçleri (002-009'da belgelenmiş geri alma)
  llm/         model istemcisi
  evaluation/  sınav dışa verme, yeniden oynatma, puanlama, gerileme kapısı
  worker/      sürekli işçi (giriş klasörü -> yükle -> grupla -> triyaj)
  fallback/    okunamayan kayıtlar için isteğe bağlı model yedeği
  fetchers/    gerçek veri olarak kullanılan herkese açık issue'ların indiricisi
  checks/      kişisel veri taraması
  resources/   varlık takma adları, öncelik kuralları, giriş kaynağı eşlemesi
docker/        geliştirme veritabanının başlangıç betiği
eval/          sınav dosyaları (sentetik), etiket dosyaları (yalnız sayılar), gerileme tabanları
tests/         birim testleri; veritabanı testleri ayrı bir `_test` veritabanı kullanır
```

## Testler

```bash
docker compose --profile dev up -d db-dev
python -m pytest            # yazıldığı sırada 1796 test; veritabanı testleri db-dev ister
ruff check . && ruff format --check .
python -m cribrum.checks.personal_data   # her commit'ten önce elle çalıştırılır
```

## Veri ve gizlilik

- Gerçek ham veri yerel makinede kalır (`data/raw/`, git'te değil). Depoda özgün issue metni
  yoktur; etiket dosyaları yalnız issue numaralarını ve etiketleri içerir.
- Destek formu, issue takipçisi, depo raporu ve telemetri adaptörleri e-postaları, Türkiye telefon
  numaralarını, T.C. kimlik numaralarını ve vergi numaralarını maskeler (yalnız mesaj ya da not
  metninde). Uygulama logu ve durum sayfası adaptörleri maskelemez; kişi adları ve dosya yolları
  henüz hiçbir adaptörce maskelenmez.
- Bir betik depoyu kişisel veri için tarar. Her commit'ten önce elle çalıştırılır, bir kanca
  (hook) ile zorlanmaz.
- Bu proje, yazarın yönlendirmesiyle bir yapay zekâ kodlama yardımcısıyla (Claude Code) yazıldı.
  Yapay zekânın neyi yazdığının dosya dosya bir kaydı henüz bu depoda yok.

## Lisans

Apache-2.0, bkz. [LICENSE](LICENSE).
