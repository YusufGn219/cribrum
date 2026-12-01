-- 009: kartı bulunamayan olayda da modele yalnız "acil mi?" sorulabilir.
--
-- Aday kart yoksa (`no_procedure`) ya da paket belirsizse (`ambiguous_pack`) kart seçtirilmez,
-- olay yine insana gider. Ama kullanıcı yazısı varsa model yalnız acil yargısı verir: "evet"
-- önceliği acile çıkarır ve neden `model_urgent` olur. Önceden bu iki nedenle yazılan satırlarda
-- model hiç çağrılmıyordu (`attempts = 0`); artık çağrılmış olabilir.
--
-- Değişen tek şey: "attempts = 0 yalnız bu iki nedenle" eşdeğerliği tek yönlü olur. Bu iki
-- nedenle `attempts > 0` serbesttir; diğer nedenler (ve kartlı öneriler) için model çağrısı
-- zorunlu kalır (`triage_model_matches_attempts` ve `model_urgent` kısıtları aynen sürer).
-- Var olan satırlar değişmez.
--
-- İkinci değişiklik: 008, `model_urgent` nedenini her zaman kartlı ve eylemli ister. Kartı
-- bulunamayan olayda model acil derse neden yine `model_urgent` olur (öncelik kaynağıyla
-- eşdeğerlik sürer), ama kart yoktur. Bu yüzden tamlık koşulu `model_urgent` için yalnız kart
-- varsa aranır; kartsız `model_urgent` satırı kartsız ve eylemsiz olmak zorundadır (aday ya da
-- paket belirsizliği yüzünden).
ALTER TABLE triage_results DROP CONSTRAINT triage_uncalled_reason;
ALTER TABLE triage_results ADD CONSTRAINT triage_uncalled_reason
    CHECK (attempts > 0 OR escalation_reason IN ('no_procedure', 'ambiguous_pack'));

ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_is_complete;
ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_is_complete
    CHECK ((status <> 'suggested'
            AND escalation_reason IS DISTINCT FROM 'unverified_urgent'
            AND NOT (escalation_reason IS NOT DISTINCT FROM 'model_urgent'
                     AND runbook_id IS NOT NULL)) OR (
        pack IS NOT NULL
        AND runbook_id IS NOT NULL
        AND priority IS NOT NULL
        AND summary IS NOT NULL AND btrim(summary, E' \t\r\n') <> ''
        AND suggested_action IS NOT NULL AND btrim(suggested_action, E' \t\r\n') <> ''
        AND attempts >= 1
    ));

-- Üçüncü değişiklik: belirsiz pakette de acil yargısı sorulur; acil denirse neden `model_urgent`
-- olur. Bu yüzden "paket belirsiz" ile `ambiguous_pack` nedeni artık eşdeğer değil: belirsiz
-- paketin nedeni bu ikisinden biridir, `ambiguous_pack` nedeni ise yalnız belirsiz pakette olur.
ALTER TABLE triage_results DROP CONSTRAINT triage_ambiguous_method_matches_reason;
ALTER TABLE triage_results ADD CONSTRAINT triage_ambiguous_method_matches_reason
    CHECK ((pack_method <> 'ambiguous' OR escalation_reason IN ('ambiguous_pack', 'model_urgent'))
           AND (escalation_reason IS DISTINCT FROM 'ambiguous_pack' OR pack_method = 'ambiguous'));

ALTER TABLE triage_results ADD CONSTRAINT triage_cardless_model_urgent_has_no_card
    CHECK (escalation_reason IS DISTINCT FROM 'model_urgent'
           OR runbook_id IS NOT NULL
           OR (suggested_action IS NULL
               AND cited_signal_ids = '{}'
               AND (pack_method = 'ambiguous' OR candidates = '[]'::jsonb)));

-- Geri alma (elle). Önce şu iki sorgu 0 vermeli, yoksa eski kısıtlar bu satırlarla eklenemez:
-- SELECT count(*) FROM triage_results WHERE attempts > 0 AND escalation_reason IN ('no_procedure', 'ambiguous_pack');
-- SELECT count(*) FROM triage_results WHERE escalation_reason = 'model_urgent' AND (runbook_id IS NULL OR pack_method = 'ambiguous');
--   BEGIN;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_cardless_model_urgent_has_no_card;
--   ALTER TABLE triage_results DROP CONSTRAINT triage_ambiguous_method_matches_reason;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_ambiguous_method_matches_reason CHECK ((pack_method = 'ambiguous') = (escalation_reason IS NOT DISTINCT FROM 'ambiguous_pack'));
--   ALTER TABLE triage_results DROP CONSTRAINT triage_suggested_is_complete;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_suggested_is_complete CHECK ((status <> 'suggested' AND escalation_reason IS DISTINCT FROM 'unverified_urgent' AND escalation_reason IS DISTINCT FROM 'model_urgent') OR (pack IS NOT NULL AND runbook_id IS NOT NULL AND priority IS NOT NULL AND summary IS NOT NULL AND btrim(summary, E' \t\r\n') <> '' AND suggested_action IS NOT NULL AND btrim(suggested_action, E' \t\r\n') <> '' AND attempts >= 1));
--   ALTER TABLE triage_results DROP CONSTRAINT triage_uncalled_reason;
--   ALTER TABLE triage_results ADD CONSTRAINT triage_uncalled_reason CHECK ((attempts = 0) = COALESCE(escalation_reason IN ('no_procedure', 'ambiguous_pack'), false));
--   DELETE FROM schema_migrations WHERE version = 9;
--   COMMIT;
