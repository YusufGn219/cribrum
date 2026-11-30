-- 003: triyaj sonuçları.
--
-- Bu tablo geçmiştir: her triyaj yeni satır yazar, satır güncellenmez ve silinmez.
-- `incident_id` bilerek yabancı anahtar DEĞİLDİR: `incidents` türetilmiş veridir ve her
-- gruplamada silinip yeniden yazılabilir. Olay silinse de sonuç ve olay kimliği kalır.
-- CHECK içindeki koşul NULL sonuç verirse satır kabul edilir; bu yüzden NULL olabilen
-- sütunlar koşullarda açıkça `IS NOT NULL` ile sınanır.

CREATE TABLE triage_results (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id       text NOT NULL CHECK (incident_id ~ '^[0-9a-f]{64}$'),
    -- Modele verilen sinyaller; model çağrılmadıysa kararın dayandığı sinyaller.
    signal_ids        text[] NOT NULL
                      CHECK (cardinality(signal_ids) >= 1
                             AND array_position(signal_ids, NULL) IS NULL),
    -- Modelin dayandığını söylediği sinyaller. Yükseltilen sonuçta verilmemiş bir kimlik
    -- de olabilir (`unknown_signal`): model ne dediyse saklanır.
    cited_signal_ids  text[] NOT NULL CHECK (array_position(cited_signal_ids, NULL) IS NULL),
    status            text NOT NULL CHECK (status IN ('suggested', 'escalated')),
    -- `unverified_urgent`: öneri geçerli ama acil yalnız kullanıcı yazısından geliyor ve
    -- makine kaynağında kanıt yok; kart ve eylem saklanır.
    escalation_reason text
                      CHECK (escalation_reason IN ('no_procedure', 'ambiguous_pack',
                             'invalid_output', 'unknown_runbook', 'unknown_signal',
                             'unverified_urgent')),
    pack              text CHECK (pack <> ''),
    pack_method       text NOT NULL
                      CHECK (pack_method IN ('source', 'keywords', 'forced', 'ambiguous', 'none')),
    -- {"paket": puan}
    pack_scores       jsonb NOT NULL CHECK (jsonb_typeof(pack_scores) = 'object'),
    -- [{"runbook_id": "ABC-01", "score": 1.5}]
    candidates        jsonb NOT NULL CHECK (jsonb_typeof(candidates) = 'array'),
    runbook_id        text CHECK (runbook_id <> ''),
    -- Koddan hesaplanır; yükseltilen sonuçta da hesaplanabiliyorsa doludur.
    priority          text CHECK (priority IN ('bilgi', 'izle', 'mudahale', 'acil')),
    -- Önceliğin nereden geldiği: tür tablosu, ifade, varlık tabanı, modelin söylediği tür ya
    -- da isteme giremediği için türü alınamamış sinyalin tabanı (`unprompted`).
    priority_source   text CHECK (priority_source IN ('kind', 'phrase', 'entity', 'model_kind',
                                                      'unprompted')),
    -- Yalnız öncelik acilken dolu: acil makine kaynağından mı (`machine`), kullanıcı
    -- yazısından gelip makine kaynağıyla doğrulanmış mı (`verified`), doğrulanmamış mı.
    urgency_evidence  text CHECK (urgency_evidence IN ('machine', 'verified', 'unverified')),
    -- Sinyal başlıklarından aynen (modelden değil).
    summary           text,
    suggested_action  text,
    model             text CHECK (model <> ''),
    attempts          integer NOT NULL CHECK (attempts >= 0),
    -- NaN ve sonsuz da reddedilir (Postgres'te NaN, 'Infinity'den büyüktür).
    duration_seconds  double precision
                      CHECK (duration_seconds >= 0 AND duration_seconds < 'Infinity'),
    prompt_tokens     integer CHECK (prompt_tokens >= 0),
    completion_tokens integer CHECK (completion_tokens >= 0),
    created_at        timestamptz NOT NULL DEFAULT now(),

    -- Yükseltme nedeni yalnız ve her zaman 'escalated' durumunda vardır.
    CONSTRAINT triage_reason_matches_status
        CHECK ((status = 'escalated') = (escalation_reason IS NOT NULL)),
    CONSTRAINT triage_priority_has_source
        CHECK ((priority IS NULL) = (priority_source IS NULL)),
    CONSTRAINT triage_model_kind_needs_a_call
        CHECK (priority_source IS NULL OR priority_source NOT IN ('model_kind', 'unprompted')
               OR attempts > 0),
    -- Acil öncelik her zaman kanıt durumuyla yazılır; acil değilse kanıt alanı boştur.
    CONSTRAINT triage_evidence_matches_priority
        CHECK ((urgency_evidence IS NOT NULL) = (priority IS NOT DISTINCT FROM 'acil')),
    -- Doğrulanmamış acil öneri olarak kalamaz (başka nedenle yükseltilmiş olabilir).
    CONSTRAINT triage_unverified_is_escalated
        CHECK (urgency_evidence IS DISTINCT FROM 'unverified' OR status = 'escalated'),
    CONSTRAINT triage_unverified_reason_needs_unverified
        CHECK (escalation_reason IS DISTINCT FROM 'unverified_urgent'
               OR urgency_evidence IS NOT DISTINCT FROM 'unverified'),
    -- Öneri ve kanıt yüzünden yükseltilen öneri tamdır.
    CONSTRAINT triage_suggested_is_complete
        CHECK ((status <> 'suggested'
                AND escalation_reason IS DISTINCT FROM 'unverified_urgent') OR (
            pack IS NOT NULL
            AND runbook_id IS NOT NULL
            AND priority IS NOT NULL
            AND summary IS NOT NULL AND btrim(summary, E' \t\r\n') <> ''
            AND suggested_action IS NOT NULL AND btrim(suggested_action, E' \t\r\n') <> ''
            AND attempts >= 1
        )),
    -- Önerilen kart adaylardan biri, dayanılan sinyaller verilenlerin içinden olmalıdır.
    CONSTRAINT triage_suggested_runbook_is_a_candidate
        CHECK ((status <> 'suggested'
                AND escalation_reason IS DISTINCT FROM 'unverified_urgent')
               OR runbook_id IS NULL
               OR candidates @> jsonb_build_array(jsonb_build_object('runbook_id', runbook_id))),
    CONSTRAINT triage_suggested_cites_given_signals
        CHECK ((status <> 'suggested'
                AND escalation_reason IS DISTINCT FROM 'unverified_urgent')
               OR cited_signal_ids <@ signal_ids),
    CONSTRAINT triage_pack_matches_method
        CHECK ((pack IS NOT NULL) = (pack_method IN ('source', 'keywords', 'forced'))),
    CONSTRAINT triage_ambiguous_method_matches_reason
        CHECK ((pack_method = 'ambiguous')
               = (escalation_reason IS NOT DISTINCT FROM 'ambiguous_pack')),
    -- attempts = 0: model çağrılmadı. Bu iki nedenle ve yalnız model çağrılmadan yazılır:
    -- aday kart yoksa ya da paket belirsizse model çağrılmaz. Modelin "uygun kart yok"
    -- seçeneği yoktur; aday olmayan kart söylerse neden `unknown_runbook` olur.
    CONSTRAINT triage_uncalled_reason
        CHECK ((attempts = 0)
               = COALESCE(escalation_reason IN ('no_procedure', 'ambiguous_pack'), false)),
    CONSTRAINT triage_model_matches_attempts
        CHECK ((attempts > 0) = (model IS NOT NULL)),
    -- Çağrılmış modelde süre ve belirteç sayıları bilinmeyebilir (ör. yanıt alınamadı).
    CONSTRAINT triage_uncalled_has_no_usage
        CHECK (attempts > 0 OR (duration_seconds IS NULL AND prompt_tokens IS NULL
               AND completion_tokens IS NULL))
);

CREATE INDEX triage_results_incident_idx ON triage_results (incident_id, id);

-- Geri alma (elle). Tablo geçmiş veridir: önce arşivlenmelidir, ör.
--   pg_dump --data-only --table=triage_results ... > triage_results_arsiv.sql
-- Triyajın kapattığı `incidents.needs_triage` bayrakları kendiliğinden açılmaz; yeniden
-- triyaj istenirse DROP'tan önce o olaylarda bayrak elle açılır. Sonra tek işlemde:
--   BEGIN;
--   DROP TABLE triage_results;
--   DELETE FROM schema_migrations WHERE version = 3;
--   COMMIT;
