-- 001: ham kayıt, sinyal ve karantina tabloları.
-- Kimlikler şemadaki SHA-256 değerleridir; aynı kayıt ikinci kez yazılamaz.

CREATE TABLE raw_records (
    raw_id      text PRIMARY KEY CHECK (raw_id ~ '^[0-9a-f]{64}$'),
    source_id   text NOT NULL,
    locator     text,
    content     text NOT NULL,
    received_at timestamptz NOT NULL,
    stored_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE signals (
    id          text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{64}$'),
    raw_ref     text NOT NULL UNIQUE REFERENCES raw_records (raw_id),
    source_id   text NOT NULL,
    source_type text NOT NULL,
    received_at timestamptz NOT NULL,
    occurred_at timestamptz,
    entity      text NOT NULL,
    kind        text NOT NULL,
    title       text NOT NULL,
    body        text NOT NULL,
    truncated   boolean NOT NULL,
    attributes  jsonb NOT NULL,
    dedup_key   text,
    confidence  double precision NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    provenance  jsonb NOT NULL,
    stored_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX signals_entity_occurred_idx ON signals (entity, occurred_at);
CREATE INDEX signals_dedup_key_idx ON signals (dedup_key);

-- Reddedilen kayıt kaybolmaz: ham kaydı saklanır, nedeni burada yazılıdır.
CREATE TABLE quarantine (
    raw_id    text PRIMARY KEY REFERENCES raw_records (raw_id),
    reason    text NOT NULL
              CHECK (reason IN ('no_adapter', 'parse_error', 'adapter_error', 'invalid_output')),
    detail    text NOT NULL,
    adapter   text,
    stored_at timestamptz NOT NULL DEFAULT now()
);

-- Alım her yeni ham kayıt için ikisinden yalnız birini yazar: sinyal ya da karantina.
