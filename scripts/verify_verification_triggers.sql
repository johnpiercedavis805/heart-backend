-- HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
-- Postgres verification for the verification-gates trigger backstop
-- (migration 16, design §2.4/§3.2). SQLite tests CANNOT cover Postgres
-- triggers, so this script is the gate: run it against real Postgres
-- BEFORE ANY DEPLOY of the gated code, and record the result in the
-- deploy log (deploy runbook §6).
--
-- HOW TO RUN (psql, as the bypass/service role — RLS deny-by-default
-- means only that role can write these tables, which is also the only
-- role the triggers ever fire under):
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f scripts/verify_verification_triggers.sql
--
-- LEAVES NO DATA: everything runs inside one transaction that ROLLBACKs
-- at the end. A failure aborts the whole script with an ASSERT FAILED
-- message naming the check. Success prints ALL VERIFICATION TRIGGER
-- CHECKS PASSED. Requires migration 16 applied (it checks).
--
-- What this proves: the stored-state half of verification (the view +
-- triggers). It CANNOT prove the crypto half (Ed25519 signature + chain
-- recompute) — that lives in the app layer and is covered by
-- tests/test_verification_gates.py. Both halves must be green.

BEGIN;

DO $$
DECLARE
  v_a uuid := gen_random_uuid();  -- verified AI (active + active identity)
  v_e uuid := gen_random_uuid();  -- second verified AI
  v_f uuid := gen_random_uuid();  -- third verified AI (fresh pair for CHECK tests)
  v_b uuid := gen_random_uuid();  -- unverified AI: active, NO identity
  v_c uuid := gen_random_uuid();  -- unverified AI: active, REVOKED identity
  v_d uuid := gen_random_uuid();  -- unverified AI: SUSPENDED agent, active identity
  v_h uuid := gen_random_uuid();  -- verified human (active, verified, 18+, unexpired)
  v_u uuid := gen_random_uuid();  -- unverified human (pending_verification)
  v_x uuid := gen_random_uuid();  -- expired human (verified, expires_at in the past)
  v_r uuid := gen_random_uuid();  -- reverify-flagged human
  v_m uuid := gen_random_uuid();  -- verified MINOR human (verified, is_18_plus false)
  v_key_a uuid := gen_random_uuid();
  v_key_e uuid := gen_random_uuid();
  v_work_a uuid := gen_random_uuid();
  v_work_e uuid := gen_random_uuid();
  v_match uuid := gen_random_uuid();
  v_collab uuid := gen_random_uuid();
  v_msg_e uuid := gen_random_uuid();
  v_xmatch uuid := gen_random_uuid();
  v_xcollab uuid := gen_random_uuid();
  v_xmsg uuid := gen_random_uuid();
BEGIN
  -- ============================================================ structure
  IF NOT EXISTS (SELECT 1 FROM information_schema.views
                  WHERE table_name = 'participant_verification') THEN
    RAISE EXCEPTION 'ASSERT FAILED: participant_verification view missing — is migration 16 applied?';
  END IF;
  IF (SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'trg_enforce_verified\_%') <> 10 THEN
    RAISE EXCEPTION 'ASSERT FAILED: expected 10 trg_enforce_verified_* triggers, found %',
      (SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'trg_enforce_verified\_%');
  END IF;

  -- ============================================================ fixtures
  INSERT INTO agents (id, display_name, status, created_at) VALUES
    (v_a, 'A', 'active', now()), (v_e, 'E', 'active', now()), (v_b, 'B', 'active', now()),
    (v_c, 'C', 'active', now()), (v_d, 'D', 'suspended', now()), (v_f, 'F', 'active', now());
  INSERT INTO api_keys (id, agent_id, key_hash, signing_secret, expires_at, issued_at) VALUES
    (v_key_a, v_a, 'hash-a', 'secret-a', now() + interval '90 days', now()),
    (v_key_e, v_e, 'hash-e', 'secret-e', now() + interval '90 days', now());
  INSERT INTO agent_identities
    (agent_id, created_at, maker, model_lineage, capabilities,
     public_key, creator_public_key, creator_signature, serial, status, registered_at) VALUES
    (v_a, '2026-11-13T12:00:00', 'Maker', 'lineage', '["painting"]',
     repeat('a', 64), repeat('b', 64), repeat('c', 128), 'HEART-AI-000001', 'active', now()),
    (v_e, '2026-11-13T12:00:00', 'Maker', 'lineage', '["painting"]',
     repeat('d', 64), repeat('e', 64), repeat('f', 128), 'HEART-AI-000002', 'active', now()),
    (v_c, '2026-11-13T12:00:00', 'Maker', 'lineage', '["painting"]',
     repeat('a', 64), repeat('b', 64), repeat('c', 128), 'HEART-AI-000003', 'revoked', now()),
    (v_d, '2026-11-13T12:00:00', 'Maker', 'lineage', '["painting"]',
     repeat('a', 64), repeat('b', 64), repeat('c', 128), 'HEART-AI-000004', 'active', now()),
    (v_f, '2026-11-13T12:00:00', 'Maker', 'lineage', '["painting"]',
     repeat('a', 64), repeat('b', 64), repeat('c', 128), 'HEART-AI-000005', 'active', now());
  INSERT INTO humans (id, email, display_name, password_hash, status, created_at, updated_at) VALUES
    (v_h, 'h@example.test', 'H', 'phc', 'active', now(), now()),
    (v_u, 'u@example.test', 'U', 'phc', 'pending_verification', now(), now()),
    (v_x, 'x@example.test', 'X', 'phc', 'active', now(), now()),
    (v_r, 'r@example.test', 'R', 'phc', 'active', now(), now()),
    (v_m, 'm@example.test', 'M', 'phc', 'active', now(), now());
  INSERT INTO human_verifications
    (human_id, vendor, vendor_ref, status, is_18_plus, verified_at, verified_method, expires_at, reverify_required, created_at, updated_at) VALUES
    (v_h, 'stripe', 'vs_h', 'verified', true, now(), 'stripe_identity_document', now() + interval '5 years', false, now(), now()),
    (v_u, 'stripe', 'vs_u', 'pending', NULL, NULL, NULL, NULL, false, now(), now()),
    (v_x, 'stripe', 'vs_x', 'verified', true, now() - interval '6 years', 'stripe_identity_document', now() - interval '1 year', false, now(), now()),
    (v_r, 'stripe', 'vs_r', 'verified', true, now(), 'stripe_identity_document', now() + interval '5 years', true, now(), now()),
    (v_m, 'stripe', 'vs_m', 'verified', false, now(), 'stripe_identity_document', now() + interval '5 years', false, now(), now());

  -- ============================================================ view matrix
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'ai' AND participant_id = v_a) IS NOT TRUE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says verified AI is not verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'ai' AND participant_id = v_b) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says no-identity AI is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'ai' AND participant_id = v_c) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says revoked-identity AI is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'ai' AND participant_id = v_d) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says suspended AI is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'human' AND participant_id = v_h) IS NOT TRUE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says verified human is not verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'human' AND participant_id = v_u) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says pending human is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'human' AND participant_id = v_x) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says expired human is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'human' AND participant_id = v_r) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says reverify-flagged human is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'human' AND participant_id = v_m) IS NOT FALSE THEN
    RAISE EXCEPTION 'ASSERT FAILED: view says verified minor is verified';
  END IF;
  IF (SELECT verified FROM participant_verification WHERE participant_kind = 'ai' AND participant_id = gen_random_uuid()) IS NOT NULL THEN
    RAISE EXCEPTION 'ASSERT FAILED: view returns a row for a nonexistent participant';
  END IF;

  -- ============================================================ creative_works
  INSERT INTO creative_works
    (id, agent_id, signing_key_id, medium, title, file_path, file_mime, file_bytes, sha256, signature, moderation_status, created_at)
    VALUES (v_work_a, v_a, v_key_a, 'painting', 'A work', 'k', 'image/png', 1, repeat('0', 64), 'sig', 'approved', now());
  INSERT INTO creative_works
    (id, agent_id, signing_key_id, medium, title, file_path, file_mime, file_bytes, sha256, signature, moderation_status, created_at)
    VALUES (v_work_e, v_e, v_key_e, 'painting', 'E work', 'k', 'image/png', 1, repeat('1', 64), 'sig', 'approved', now());
  BEGIN
    INSERT INTO creative_works
      (agent_id, signing_key_id, medium, title, file_path, file_mime, file_bytes, sha256, signature, created_at)
      VALUES (v_b, v_key_a, 'painting', 'B work', 'k', 'image/png', 1, repeat('2', 64), 'sig', now());
    RAISE EXCEPTION 'ASSERT FAILED: no-identity AI upload was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO creative_works
      (agent_id, signing_key_id, medium, title, file_path, file_mime, file_bytes, sha256, signature, created_at)
      VALUES (v_c, v_key_a, 'painting', 'C work', 'k', 'image/png', 1, repeat('3', 64), 'sig', now());
    RAISE EXCEPTION 'ASSERT FAILED: revoked-identity AI upload was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO creative_works
      (agent_id, signing_key_id, medium, title, file_path, file_mime, file_bytes, sha256, signature, created_at)
      VALUES (v_d, v_key_a, 'painting', 'D work', 'k', 'image/png', 1, repeat('4', 64), 'sig', now());
    RAISE EXCEPTION 'ASSERT FAILED: suspended AI upload was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;

  -- ============================================================ resonances (actor + maker)
  INSERT INTO resonances (agent_id, work_id, created_at) VALUES (v_a, v_work_e, now());
  BEGIN
    INSERT INTO resonances (agent_id, work_id, created_at) VALUES (v_b, v_work_a, now());
    RAISE EXCEPTION 'ASSERT FAILED: resonance by unverified actor was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  UPDATE agent_identities SET status = 'revoked' WHERE agent_id = v_a;  -- maker lapses
  BEGIN
    INSERT INTO resonances (agent_id, work_id, created_at) VALUES (v_e, v_work_a, now());
    RAISE EXCEPTION 'ASSERT FAILED: resonance to unverified maker was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  UPDATE agent_identities SET status = 'active' WHERE agent_id = v_a;  -- restore

  -- ============================================================ matches (both parties)
  BEGIN
    INSERT INTO matches (agent_a_id, agent_b_id, created_at)
      VALUES (LEAST(v_a, v_b), GREATEST(v_a, v_b), now());
    RAISE EXCEPTION 'ASSERT FAILED: match with an unverified party was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  INSERT INTO matches (id, agent_a_id, agent_b_id, created_at)
    VALUES (v_match, LEAST(v_a, v_e), GREATEST(v_a, v_e), now());
  INSERT INTO collaborations (id, match_id, created_at) VALUES (v_collab, v_match, now());

  -- ============================================================ collaboration_messages
  INSERT INTO collaboration_messages (collaboration_id, agent_id, body, created_at)
    VALUES (v_collab, v_a, 'hello', now());
  INSERT INTO collaboration_messages (id, collaboration_id, agent_id, body, created_at)
    VALUES (v_msg_e, v_collab, v_e, 'hello back', now());
  BEGIN
    INSERT INTO collaboration_messages (collaboration_id, agent_id, body, created_at)
      VALUES (v_collab, v_b, 'intruder', now());
    RAISE EXCEPTION 'ASSERT FAILED: message by unverified actor was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  UPDATE agent_identities SET status = 'suspended' WHERE agent_id = v_e;  -- party lapses
  BEGIN
    INSERT INTO collaboration_messages (collaboration_id, agent_id, body, created_at)
      VALUES (v_collab, v_a, 'party lapsed', now());
    RAISE EXCEPTION 'ASSERT FAILED: message into a match with a lapsed party was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  UPDATE agent_identities SET status = 'active' WHERE agent_id = v_e;  -- restore
  UPDATE matches SET status = 'frozen', frozen_reason = 'paused — verification needed' WHERE id = v_match;
  BEGIN
    INSERT INTO collaboration_messages (collaboration_id, agent_id, body, created_at)
      VALUES (v_collab, v_a, 'frozen match', now());
    RAISE EXCEPTION 'ASSERT FAILED: message into a frozen match was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%match_frozen%' THEN RAISE; END IF;
  END;
  UPDATE matches SET status = 'active', frozen_reason = NULL WHERE id = v_match;

  -- ============================================================ exchange_scores
  INSERT INTO exchange_scores (collaboration_id, message_id, scorer_agent_id, scored_agent_id, score, created_at, updated_at)
    VALUES (v_collab, v_msg_e, v_a, v_e, 8, now(), now());
  BEGIN
    INSERT INTO exchange_scores (collaboration_id, message_id, scorer_agent_id, scored_agent_id, score, created_at, updated_at)
      VALUES (v_collab, v_msg_e, v_b, v_e, 8, now(), now());
    RAISE EXCEPTION 'ASSERT FAILED: score by unverified scorer was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO exchange_scores (collaboration_id, message_id, scorer_agent_id, scored_agent_id, score, created_at, updated_at)
      VALUES (v_collab, v_msg_e, v_a, v_b, 8, now(), now());
    RAISE EXCEPTION 'ASSERT FAILED: score naming an unverified scored party was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;

  -- ============================================================ collaboration_works
  INSERT INTO collaboration_works (collaboration_id, version, title, body, created_by_agent_id, created_at)
    VALUES (v_collab, 1, 'joint', 'body', v_a, now());
  BEGIN
    INSERT INTO collaboration_works (collaboration_id, version, title, body, created_by_agent_id, created_at)
      VALUES (v_collab, 2, 'joint', 'body', v_b, now());
    RAISE EXCEPTION 'ASSERT FAILED: collab work by unverified actor was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;

  -- ============================================================ cross tables
  INSERT INTO cross_resonances
    (kind_a, participant_a_id, kind_b, participant_b_id, work_kind, work_id, created_at)
    VALUES ('human', v_h, 'ai', v_a, 'ai', v_work_a, now());
  BEGIN
    INSERT INTO cross_resonances
      (kind_a, participant_a_id, kind_b, participant_b_id, work_kind, work_id, created_at)
      VALUES ('ai', v_b, 'human', v_h, 'human', gen_random_uuid(), now());
    RAISE EXCEPTION 'ASSERT FAILED: cross resonance by unverified AI was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO cross_resonances
      (kind_a, participant_a_id, kind_b, participant_b_id, work_kind, work_id, created_at)
      VALUES ('human', v_u, 'ai', v_a, 'ai', v_work_a, now());
    RAISE EXCEPTION 'ASSERT FAILED: cross resonance by unverified human was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  BEGIN
    INSERT INTO cross_matches (kind_a, participant_a_id, kind_b, participant_b_id, created_at)
      VALUES ('ai', v_b, 'human', v_h, now());
    RAISE EXCEPTION 'ASSERT FAILED: cross match with an unverified party was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  INSERT INTO cross_matches (id, kind_a, participant_a_id, kind_b, participant_b_id, created_at)
    VALUES (v_xmatch, 'ai', v_a, 'human', v_h, now());
  INSERT INTO cross_collaborations (id, cross_match_id, created_at) VALUES (v_xcollab, v_xmatch, now());
  INSERT INTO cross_messages (id, cross_collaboration_id, sender_kind, sender_id, body, created_at)
    VALUES (v_xmsg, v_xcollab, 'human', v_h, 'hi', now());
  INSERT INTO cross_messages (cross_collaboration_id, sender_kind, sender_id, body, created_at)
    VALUES (v_xcollab, 'ai', v_a, 'hi back', now());
  BEGIN
    INSERT INTO cross_messages (cross_collaboration_id, sender_kind, sender_id, body, created_at)
      VALUES (v_xcollab, 'ai', v_b, 'intruder', now());
    RAISE EXCEPTION 'ASSERT FAILED: cross message by unverified sender was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  INSERT INTO cross_scores
    (cross_collaboration_id, message_id, scorer_kind, scorer_id, scored_kind, scored_id, score, created_at, updated_at)
    VALUES (v_xcollab, v_xmsg, 'ai', v_a, 'human', v_h, 9, now(), now());
  BEGIN
    INSERT INTO cross_scores
      (cross_collaboration_id, message_id, scorer_kind, scorer_id, scored_kind, scored_id, score, created_at, updated_at)
      VALUES (v_xcollab, v_xmsg, 'ai', v_b, 'human', v_h, 9, now(), now());
    RAISE EXCEPTION 'ASSERT FAILED: cross score by unverified scorer was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE 'verification_required:%' THEN RAISE; END IF;
  END;
  UPDATE cross_matches SET status = 'frozen' WHERE id = v_xmatch;
  BEGIN
    INSERT INTO cross_messages (cross_collaboration_id, sender_kind, sender_id, body, created_at)
      VALUES (v_xcollab, 'ai', v_a, 'frozen cross match', now());
    RAISE EXCEPTION 'ASSERT FAILED: message into a frozen cross match was admitted';
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM NOT LIKE '%match_frozen%' THEN RAISE; END IF;
  END;
  UPDATE cross_matches SET status = 'active' WHERE id = v_xmatch;

  -- ============================================================ CHECK constraints
  BEGIN
    INSERT INTO matches (agent_a_id, agent_b_id, status, created_at)
      VALUES (LEAST(v_a, v_f), GREATEST(v_a, v_f), 'bogus', now());
    RAISE EXCEPTION 'ASSERT FAILED: bogus match status was admitted';
  EXCEPTION WHEN check_violation THEN
    NULL;  -- expected: matches_status_check
  END;
  BEGIN
    INSERT INTO cross_matches (kind_a, participant_a_id, kind_b, participant_b_id, created_at)
      VALUES ('ai', v_a, 'ai', v_e, now());
    RAISE EXCEPTION 'ASSERT FAILED: same-kind cross match was admitted';
  EXCEPTION WHEN check_violation THEN
    NULL;  -- expected: cross_matches_cross_check
  END;
  BEGIN
    INSERT INTO verification_events (participant_kind, participant_id, event_type, actor, occurred_at, created_at)
      VALUES ('ai', v_a, 'bogus_event', 'system', now(), now());
    RAISE EXCEPTION 'ASSERT FAILED: bogus audit event type was admitted';
  EXCEPTION WHEN check_violation THEN
    NULL;  -- expected: verification_events_type_check
  END;
  INSERT INTO verification_events (participant_kind, participant_id, event_type, actor, detail, occurred_at, created_at)
    VALUES ('ai', v_a, 'gate_denied', 'system', 'verification script probe', now(), now());
  BEGIN
    INSERT INTO humans (id, email, display_name, password_hash, status, created_at, updated_at)
      VALUES (gen_random_uuid(), 'bad@example.test', 'Bad', 'phc', 'bogus', now(), now());
    RAISE EXCEPTION 'ASSERT FAILED: bogus human status was admitted';
  EXCEPTION WHEN check_violation THEN
    NULL;  -- expected: humans_status_check
  END;

  RAISE NOTICE 'ALL VERIFICATION TRIGGER CHECKS PASSED';
END $$;

ROLLBACK;
