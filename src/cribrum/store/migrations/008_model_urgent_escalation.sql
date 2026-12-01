-- 008: modelin yükselttiği acil her zaman insana gider (yükseltme nedeni `model_urgent`).
--
-- Öncelik sırası değişmez: öncelik yine acil, kaynak `model_urgent`. Değişen yalnız yönlendirme:
-- kanıt bulunsa da bulunmasa da sonuç `escalated` olur; kart ve eylem saklanır (öneri tamdır).
-- Kanıt durumu (`urgency_evidence`) yine yazılır. Yalnız kısıtlar değişir; var olan satırlar
-- değişmez.
ALTER TABLE triage_results DROP CONSTRAINT triage_results_escalation_reason_check;
ALTER TABLE triage_results ADD CONSTRAINT triage_results_escalation_reason_check
    CHECK (escalation_reason IN ('no_procedure', 'ambiguous_pack', 'invalid_output',
                                 'unknown_runbook', 'unknown_signal', 'unverified_urgent',
                                 'model_urgent'));

-- Öneri kuralları (tam, aday kart, verilen sinyaller) `model_urgent` için de geçerlidir;
-- 003'te `unverified_urgent` için olduğu gibi.
ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_is_complete;
ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_is_complete
    CHECK ((status <> 'suggested'
            AND escalation_reason IS DISTINCT FROM 'unverified_urgent'
            AND escalation_reason IS DISTINCT FROM 'model_urgent') OR (
        pack IS NOT NULL
        AND runbook_id IS NOT NULL
        AND priority IS NOT NULL
        AND summary IS NOT NULL AND btrim(summary, E' \t\r\n') <> ''
        AND suggested_action IS NOT NULL AND btrim(suggested_action, E' \t\r\n') <> ''
        AND attempts >= 1
    ));

ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_runbook_is_a_candidate;
ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_runbook_is_a_candidate
    CHECK ((status <> 'suggested'
            AND escalation_reason IS DISTINCT FROM 'unverified_urgent'
            AND escalation_reason IS DISTINCT FROM 'model_urgent')
           OR runbook_id IS NULL
           OR candidates @> jsonb_build_array(jsonb_build_object('runbook_id', runbook_id)));

ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_cites_given_signals;
ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_cites_given_signals
    CHECK ((status <> 'suggested'
            AND escalation_reason IS DISTINCT FROM 'unverified_urgent'
            AND escalation_reason IS DISTINCT FROM 'model_urgent')
           OR cited_signal_ids <@ signal_ids);

-- Modelin yükselttiği acil öneri olarak kalamaz ve bu neden yalnız o kaynakla yazılır:
-- kaynak `model_urgent` ise neden de `model_urgent`, tersi de geçerlidir. (Reddedilen yanıtın
-- acil yargısı önceliğe katılmadığı için başka bir nedenle birlikte görünmez.)
ALTER TABLE triage_results ADD CONSTRAINT triage_model_urgent_goes_to_a_human
    CHECK ((priority_source IS NOT DISTINCT FROM 'model_urgent')
           = (escalation_reason IS NOT DISTINCT FROM 'model_urgent'));

-- Geri alma (elle, tek işlemde; işçiler durdurulmalıdır). `model_urgent` nedenli satır varsa
-- eski kısıt eklenemez ve işlem geri döner: tablo geçmiş veridir, önce arşivlenmelidir.
--   BEGIN;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_model_urgent_goes_to_a_human;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_cites_given_signals;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_cites_given_signals CHECK ((status <> 'suggested' AND escalation_reason IS DISTINCT FROM 'unverified_urgent') OR cited_signal_ids <@ signal_ids);
--   ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_runbook_is_a_candidate;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_runbook_is_a_candidate CHECK ((status <> 'suggested' AND escalation_reason IS DISTINCT FROM 'unverified_urgent') OR runbook_id IS NULL OR candidates @> jsonb_build_array(jsonb_build_object('runbook_id', runbook_id)));
--   ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_is_complete;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_is_complete CHECK ((status <> 'suggested' AND escalation_reason IS DISTINCT FROM 'unverified_urgent') OR (pack IS NOT NULL AND runbook_id IS NOT NULL AND priority IS NOT NULL AND summary IS NOT NULL AND btrim(summary, E' \t\r\n') <> '' AND suggested_action IS NOT NULL AND btrim(suggested_action, E' \t\r\n') <> '' AND attempts >= 1));
--   ALTER TABLE triage_results DROP CONSTRAINT triage_results_escalation_reason_check;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_results_escalation_reason_check CHECK (escalation_reason IN ('no_procedure', 'ambiguous_pack', 'invalid_output', 'unknown_runbook', 'unknown_signal', 'unverified_urgent'));
--   DELETE FROM schema_migrations WHERE version = 8;
--   COMMIT;
