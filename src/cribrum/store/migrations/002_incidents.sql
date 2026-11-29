-- 002: olay (incident) tablosu, sinyalin olay bağı ve karantinanın çözülme zamanı.
--
-- `incidents` türetilmiş veridir: her gruplama koşusunda `signals` tablosundan baştan
-- kurulur. Kaynak veri `signals`'tadır; olaylar silinip yeniden yazılabilir.

CREATE TABLE incidents (
    id           text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{64}$'),
    first_at     timestamptz NOT NULL,
    last_at      timestamptz NOT NULL,
    signal_count integer NOT NULL CHECK (signal_count >= 1),
    -- Her olayın en az bir sinyali, dolayısıyla en az bir varlığı ve kaynak türü vardır.
    entities     text[] NOT NULL
                 CHECK (cardinality(entities) >= 1 AND array_position(entities, NULL) IS NULL),
    source_types text[] NOT NULL
                 CHECK (cardinality(source_types) >= 1
                        AND array_position(source_types, NULL) IS NULL),
    -- 'unknown' türü saklanmadığından boş olabilir; ama NULL ya da NULL öğe olamaz.
    kinds        text[] NOT NULL CHECK (array_position(kinds, NULL) IS NULL),
    needs_triage boolean NOT NULL,
    -- Bu satırı yazan gruplama koşusunun zamanı.
    grouped_at   timestamptz NOT NULL DEFAULT now(),
    CHECK (first_at <= last_at)
);

-- Olay silinince sinyal kalır, yalnız bağı boşalır: tam yeniden kurulum eski olayları
-- silebilir. NULL = henüz gruplanmamış.
ALTER TABLE signals
    ADD COLUMN incident_id text REFERENCES incidents (id) ON DELETE SET NULL;

CREATE INDEX signals_incident_id_idx ON signals (incident_id);

-- Karantinadaki kayıt sonradan başarıyla çevrilirse satır silinmez, zamanı yazılır.
-- NULL = çözülmemiş. Zaman veritabanında `now()` ile yazılmalıdır (saat farkı).
ALTER TABLE quarantine
    ADD COLUMN resolved_at timestamptz,
    ADD CONSTRAINT quarantine_resolved_after_stored
        CHECK (resolved_at IS NULL OR resolved_at >= stored_at);

-- Geri alma (elle, tek işlemde; önce `quarantine.resolved_at` arşivlenmelidir, olaylar
-- türetilmiş olduğundan yeniden kurulabilir):
--   BEGIN;
--   ALTER TABLE quarantine DROP CONSTRAINT quarantine_resolved_after_stored;
--   ALTER TABLE quarantine DROP COLUMN resolved_at;
--   DROP INDEX signals_incident_id_idx;
--   ALTER TABLE signals DROP COLUMN incident_id;
--   DROP TABLE incidents;
--   DELETE FROM schema_migrations WHERE version = 2;
--   COMMIT;
