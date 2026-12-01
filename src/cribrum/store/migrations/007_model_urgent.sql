-- 007: önceliğin yeni kaynağı `model_urgent` (izlenebilirlik).
--
-- Model kullanıcı yazısındaki bir sinyale acil derse kod önceliği acile yükseltir; bunun
-- modelin türünden (`model_kind`) ayrı görülebilmesi için ayrı bir değer yazılır. Yalnız
-- kısıtlar değişir; var olan satırlar değişmez.
ALTER TABLE triage_results DROP CONSTRAINT triage_results_priority_source_check;
ALTER TABLE triage_results ADD CONSTRAINT triage_results_priority_source_check
    CHECK (priority_source IN ('kind', 'phrase', 'entity', 'model_urgent', 'model_kind',
                               'unprompted'));

ALTER TABLE triage_results DROP CONSTRAINT triage_model_kind_needs_a_call;
ALTER TABLE triage_results ADD CONSTRAINT triage_model_kind_needs_a_call
    CHECK (priority_source IS NULL
           OR priority_source NOT IN ('model_urgent', 'model_kind', 'unprompted')
           OR attempts > 0);

-- Model yargısı yalnız yükseltir: bu kaynaktan gelen öncelik her zaman acildir.
ALTER TABLE triage_results ADD CONSTRAINT triage_model_urgent_is_urgent
    CHECK (priority_source IS DISTINCT FROM 'model_urgent'
           OR priority IS NOT DISTINCT FROM 'acil');

-- Geri alma (elle, tek işlemde; işçiler durdurulmalıdır). `model_urgent` satırı varsa eski
-- kısıt eklenemez ve işlem geri döner: tablo geçmiş veridir, önce arşivlenip nasıl
-- saklanacağına ayrıca karar verilmelidir.
--   BEGIN;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_model_urgent_is_urgent;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_model_kind_needs_a_call;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_model_kind_needs_a_call CHECK (priority_source IS NULL OR priority_source NOT IN ('model_kind', 'unprompted') OR attempts > 0);
--   ALTER TABLE triage_results DROP CONSTRAINT triage_results_priority_source_check;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_results_priority_source_check CHECK (priority_source IN ('kind', 'phrase', 'entity', 'model_kind', 'unprompted'));
--   DELETE FROM schema_migrations WHERE version = 7;
--   COMMIT;
