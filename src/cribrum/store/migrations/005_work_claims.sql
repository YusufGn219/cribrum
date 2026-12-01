-- 005: sürekli çalışan işçiler için süreli sahiplenme (lease) ve deneme sayısı.
--
-- Bu tablolar işletim durumudur (kim, ne zamana dek, kaç deneme), kaynak veri değildir.
-- Bir satır, karantina kaydını ya da olayı modele gönderecek işçinin "bu iş bende" kaydıdır:
-- - Sahiplenme alanları (`claimed_by`, `claim_token`, `claimed_at`, `lease_until`) birlikte
--   dolu ya da birlikte boştur. Boş = kimsede değil. `lease_until` geçmişse sahibi ölmüş
--   sayılır, iş yeniden alınabilir. Zaman her zaman veritabanının `now()`'ıdır (saat farkı).
-- - `attempts`: alınıp başarıyla bitmeyen sahiplenme sayısı (ölen işçininki de sayılır,
--   böylece işçiyi çökerten kayıt sonsuza dek alınmaz). Başarıda sıfırlanır.
-- - `retry_at`: başarısızlıktan sonra en erken yeniden alınma zamanı (geri çekilme).
-- - `gave_up_at`: kalıcı başarısızlık; satır kendiliğinden bir daha alınmaz. Elle komutlar
--   (`reprocess --llm`, `triage`) sahiplenmeye bakmaz, bu yüzden elle yeniden denenebilir.
-- - `last_error`: kısa hata etiketi (ör. `invalid_output`, `LLMTimeoutError`); kayıt
--   içeriği yazılmaz.
-- CHECK içindeki koşul NULL sonuç verirse satır kabul edilir; NULL olabilen sütunlar
-- koşullarda açıkça `IS NULL` / `IS NOT NULL` ile sınanır.

-- Karantina satırları silinmez: bağ gerçek yabancı anahtardır.
CREATE TABLE quarantine_claims (
    raw_id      text PRIMARY KEY REFERENCES quarantine (raw_id),
    claimed_by  text CHECK (char_length(claimed_by) BETWEEN 1 AND 200),
    claim_token uuid,
    claimed_at  timestamptz,
    lease_until timestamptz,
    attempts    integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error  text CHECK (char_length(last_error) BETWEEN 1 AND 200),
    retry_at    timestamptz,
    gave_up_at  timestamptz,

    CONSTRAINT quarantine_claim_lease_is_whole
        CHECK ((claimed_by IS NULL) = (claim_token IS NULL)
               AND (claim_token IS NULL) = (claimed_at IS NULL)
               AND (claimed_at IS NULL) = (lease_until IS NULL)),
    CONSTRAINT quarantine_claim_lease_after_claim
        CHECK (lease_until IS NULL OR lease_until > claimed_at),
    CONSTRAINT quarantine_claim_gave_up_has_error
        CHECK (gave_up_at IS NULL OR last_error IS NOT NULL)
);

-- `incident_id` bilerek yabancı anahtar DEĞİLDİR (003'teki `triage_results` gibi):
-- `incidents` türetilmiş veridir ve her gruplamada silinip yeniden yazılabilir. Olay silinse
-- de satır kalır; olay yeniden oluşursa (aynı kimlik) deneme sayısı da kalır.
-- `incident_grouped_at`: son sahiplenmede olayın `grouped_at` değeri. Olay sonradan
-- değişmişse (yeni sinyal, gruplama satırı yeniden yazmış) vazgeçilmiş ya da geri çekilen
-- olay yeniden alınabilir ve deneme sayısı baştan başlar.
CREATE TABLE triage_claims (
    incident_id         text PRIMARY KEY CHECK (incident_id ~ '^[0-9a-f]{64}$'),
    incident_grouped_at timestamptz NOT NULL,
    claimed_by          text CHECK (char_length(claimed_by) BETWEEN 1 AND 200),
    claim_token         uuid,
    claimed_at          timestamptz,
    lease_until         timestamptz,
    attempts            integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error          text CHECK (char_length(last_error) BETWEEN 1 AND 200),
    retry_at            timestamptz,
    gave_up_at          timestamptz,

    CONSTRAINT triage_claim_lease_is_whole
        CHECK ((claimed_by IS NULL) = (claim_token IS NULL)
               AND (claim_token IS NULL) = (claimed_at IS NULL)
               AND (claimed_at IS NULL) = (lease_until IS NULL)),
    CONSTRAINT triage_claim_lease_after_claim
        CHECK (lease_until IS NULL OR lease_until > claimed_at),
    CONSTRAINT triage_claim_gave_up_has_error
        CHECK (gave_up_at IS NULL OR last_error IS NOT NULL)
);

-- Triyaj bekleyen olayların sırası: `(first_at, id)` (`list_pending_incidents` ve işçi).
-- Olaylar türetilmiş olduğundan dizin de türetilmiştir.
CREATE INDEX incidents_pending_idx ON incidents (first_at, id) WHERE needs_triage;

-- Geri alma (elle). Sahiplenme tabloları işletim durumudur, ama deneme sayıları ve hata
-- etiketleri bir daha üretilemez: önce arşivlenmelidir, ör.
--   pg_dump --data-only --table=quarantine_claims --table=triage_claims ... > claims_arsiv.sql
-- Geri almadan önce işçiler durdurulmalıdır. Sonra tek işlemde:
--   BEGIN;
--   DROP INDEX incidents_pending_idx;
--   DROP TABLE triage_claims;
--   DROP TABLE quarantine_claims;
--   DELETE FROM schema_migrations WHERE version = 5;
--   COMMIT;
