-- 004: operatörün triyaj sonuçlarına geri bildirimi; çözülmemiş karantina için sıra dizini.
--
-- `triage_feedback` geçmiştir: her geri bildirim yeni satırdır, satır güncellenmez ve
-- silinmez. Aynı sonuca yeni geri bildirim eskisini silmez; geçerli olan en yeni satırdır
-- (en büyük `id`). Serbest metin alanı bilerek yoktur.
-- `triage_results` de geçmiştir (silinmez), bu yüzden bağ gerçek yabancı anahtardır.
-- CHECK içindeki koşul NULL sonuç verirse satır kabul edilir; NULL olabilen sütunlar
-- koşullarda açıkça `IS NULL` / `IS NOT NULL` ile sınanır.

CREATE TABLE triage_feedback (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    triage_result_id   bigint NOT NULL REFERENCES triage_results (id),
    -- `approved`: sonuç doğru. `corrected`: en az bir düzeltme var.
    verdict            text NOT NULL CHECK (verdict IN ('approved', 'corrected')),
    -- Doğru kart (`core.runbooks` kimlik biçimi, ör. PAY-01). NULL = kart düzeltilmedi.
    correct_runbook_id text CHECK (correct_runbook_id ~ '^[A-Z]+-[0-9]{2,}$'),
    -- "Hiçbir kart uymuyor": doğru kartın yokluğu, kart kimliğiyle birlikte olamaz.
    no_runbook_fits    boolean NOT NULL DEFAULT false,
    -- Doğru öncelik. NULL = öncelik düzeltilmedi.
    correct_priority   text CHECK (correct_priority IN ('bilgi', 'izle', 'mudahale', 'acil')),
    created_at         timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT feedback_runbook_or_none
        CHECK (NOT (no_runbook_fits AND correct_runbook_id IS NOT NULL)),
    -- Onayda düzeltme alanı boştur.
    CONSTRAINT feedback_approved_has_no_correction
        CHECK (verdict <> 'approved' OR (correct_runbook_id IS NULL AND NOT no_runbook_fits
                                         AND correct_priority IS NULL)),
    -- Düzeltmede en az bir düzeltme vardır.
    CONSTRAINT feedback_corrected_has_a_correction
        CHECK (verdict <> 'corrected' OR correct_runbook_id IS NOT NULL OR no_runbook_fits
               OR correct_priority IS NOT NULL)
);

-- Bir sonucun geri bildirimleri (geçmiş, en yenisi en büyük `id`) ve "geri bildirim
-- bekliyor mu" sorusu.
CREATE INDEX triage_feedback_result_idx ON triage_feedback (triage_result_id, id);

-- LLM yedeğinin okuduğu sıra: çözülmemiş karantina, `(stored_at, raw_id)`.
CREATE INDEX quarantine_unresolved_idx ON quarantine (stored_at, raw_id)
    WHERE resolved_at IS NULL;

-- Geri alma (elle). 003'ün geri alması bu tablo varken yabancı anahtar yüzünden düşer:
-- önce 004 geri alınır. `triage_feedback` geçmiş veridir: önce arşivlenmelidir, ör.
--   pg_dump --data-only --table=triage_feedback ... > triage_feedback_arsiv.sql
-- Dizin türetilmiştir, arşiv gerekmez. Sonra tek işlemde:
--   BEGIN;
--   DROP INDEX quarantine_unresolved_idx;
--   DROP TABLE triage_feedback;
--   DELETE FROM schema_migrations WHERE version = 4;
--   COMMIT;
