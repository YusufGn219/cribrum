-- 006: artımlı gruplama için "gruplanmayı bekliyor" işareti ve dizinler.
--
-- `needs_grouping`: sinyal yazıldı ya da yerinde değişti, gruplama henüz görmedi. Gruplama
-- koşusu okuduğu sinyallerin işaretini aynı işlemde kapatır. Var olan satırlar `true` ile
-- gelir: göçten sonraki ilk koşu her şeyi bir kez baştan hesaplar.
-- Sinyali yerinde değiştiren her kod (`store.update_signal`) işareti açmak zorundadır; olay
-- bağı değişmediği için gruplama değişikliği başka türlü göremez.
ALTER TABLE signals ADD COLUMN needs_grouping boolean NOT NULL DEFAULT true;

CREATE INDEX signals_needs_grouping_idx ON signals (id) WHERE needs_grouping;
-- Anahtar araması 001'deki `signals_dedup_key_idx`'i kullanır.
CREATE INDEX incidents_last_at_idx ON incidents (last_at);

-- Geri alma (elle, tek işlemde; işçiler durdurulmalıdır). İşaret türetilmiş işletim
-- durumudur, arşiv gerekmez:
--   BEGIN;
--   DROP INDEX incidents_last_at_idx;
--   DROP INDEX signals_needs_grouping_idx;
--   ALTER TABLE signals DROP COLUMN needs_grouping;
--   DELETE FROM schema_migrations WHERE version = 6;
--   COMMIT;
