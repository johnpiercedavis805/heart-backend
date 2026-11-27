-- HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
-- Migration 16: verification gates (verification design §2.3/§7.1, Nov 13, 2026).
--
-- John's order (Nov 13): fix EVERY gap in the verification design. This
-- migration is the database half: identity-level status, human
-- verification expiry + re-verify flag, CHECK constraints the original
-- human migration omitted, the append-only PII-free audit spine, the
-- single verification read surface (a view), match freeze state,
-- cross-type tables, and the Postgres trigger backstop.
--
-- ADDITIVE ONLY: new columns (all with defaults, so no table rewrite),
-- new constraints, new tables, one view, trigger functions + triggers,
-- and an honestly-labeled backfill of audit history. No existing column
-- changes meaning; no table is dropped; no data is deleted. No down
-- migration exists in this repo (rollback is manual — the deploy
-- runbook names it). Apply with the app stopped (migration-5 rule).
--
-- BEFORE THIS RUNS: confirm migrations 12-15 are recorded as applied in
-- heart_schema_migrations on production Postgres (design §8, B4 —
-- UNVERIFIED from the repo). Do NOT assume; check the tracking table.
--
-- HONEST LIMITATION (design §2.4): the triggers enforce the STORED-STATE
-- half of verification only (the participant_verification view cannot
-- recompute Ed25519 signatures — crypto lives in the app). The app layer
-- is the primary gate and carries the full test suite; the triggers are
-- the backstop. Verify them with scripts/verify_verification_triggers.sql
-- against a real Postgres BEFORE any deploy of the gated code.

-- ================================================================ 1. agent_identities: identity-level status (design §2.3A)
-- revoked = the identity itself is dead (distinct from per-credential key
-- revocation). suspended = temporary freeze, reversible. delisted =
-- removed from the public registry LISTING only (serial lookup + verify
-- still work; history is never deleted). Backfill: all existing rows
-- 'active' — they passed live signature verification at registration.
alter table agent_identities
  add column status text not null default 'active',
  add column status_changed_at timestamptz,
  add column status_reason text,
  add column delisted_at timestamptz,
  add column delisted_reason text,
  add constraint agent_identities_status_check
    check (status in ('active', 'revoked', 'suspended', 'delisted'));

comment on column agent_identities.status is
  'Identity-level status (verification design §2.3A). Only active counts as verified for participation; delisted is a removal from the living system, not a cosmetic hide.';

-- ================================================================ 2. human_verifications: method, expiry, re-verify flag (design §2.3B)
-- Verification lasts 5 YEARS (John, Nov 13, 2026 — like a driver's
-- license). expires_at is set by the verified webhook handler; NULL on
-- pre-policy rows means "no expiry recorded" (the predicate treats NULL
-- as unexpired). verified_method stays NULL for pre-migration rows.
alter table human_verifications
  add column verified_method text,
  add column expires_at timestamptz,
  add column reverify_required boolean not null default false,
  add column reverify_reason text,
  add column vendor_event_id text;

comment on column human_verifications.expires_at is
  'When the verification lapses: verified_at + 5 years (John, Nov 13, 2026). NULL = no expiry recorded (pre-policy rows).';
comment on column human_verifications.reverify_required is
  'Admin-set flag (report / long absence / policy). A fresh verified Stripe session clears it.';

-- ================================================================ 3. CHECK constraints on the human status columns (design §2.3B)
-- The original migration omitted these; the pre-check fails the migration
-- LOUDLY if any existing row violates them (never silently fix data).
do $$
begin
  if exists (select 1 from humans
              where status not in ('pending_verification', 'active', 'suspended', 'banned')) then
    raise exception 'migration 16 aborted: humans has status values outside (pending_verification, active, suspended, banned)';
  end if;
  if exists (select 1 from human_sessions
              where status not in ('active', 'rotated', 'revoked')) then
    raise exception 'migration 16 aborted: human_sessions has status values outside (active, rotated, revoked)';
  end if;
  if exists (select 1 from human_verifications
              where status not in ('unverified', 'pending', 'verified', 'failed')) then
    raise exception 'migration 16 aborted: human_verifications has status values outside (unverified, pending, verified, failed)';
  end if;
end $$;

alter table humans
  add constraint humans_status_check
    check (status in ('pending_verification', 'active', 'suspended', 'banned'));
alter table human_sessions
  add constraint human_sessions_status_check
    check (status in ('active', 'rotated', 'revoked'));
alter table human_verifications
  add constraint human_verifications_status_check
    check (status in ('unverified', 'pending', 'verified', 'failed'));

-- ================================================================ 4. verification_events: the append-only audit spine (design §2.3C, §5)
-- Append-only: no UPDATE/DELETE path in the app; corrections are new
-- events. NO foreign key to agents/humans — the audit row must survive
-- account deletion. detail is PII-free by writer enforcement (the app
-- rejects DOB/ID/token-shaped payloads); this schema cannot prove that,
-- the writer + tests do.
create table verification_events (
  id              uuid primary key default gen_random_uuid(),
  occurred_at     timestamptz not null default now(),
  participant_kind text not null,
  participant_id  uuid not null,  -- NO FK: survives account deletion
  event_type      text not null,
  actor           text not null,  -- 'system' | 'stripe_webhook' | 'admin' | 'backfill' | participant id
  vendor_ref      text,           -- Stripe session id (vs_...) for human events; NULL for AI
  vendor_event_id text,           -- Stripe event id, when the trigger was a webhook
  prev_status     text,
  new_status      text,
  detail          text,           -- PII-free free text / reason; NEVER DOB, ID numbers, images
  created_at      timestamptz not null default now(),
  constraint verification_events_kind_check
    check (participant_kind in ('ai', 'human')),
  constraint verification_events_type_check
    check (event_type in (
      'identity_registered', 'rollover_recorded', 'rollover_rejected',
      'identity_revoked', 'identity_reinstated', 'identity_suspended',
      'identity_delisted', 'identity_relisted',
      'verification_started', 'verification_verified', 'verification_failed',
      'verification_requires_input', 'verification_canceled',
      'verification_redacted', 'reverify_required', 'reverify_cleared',
      'gate_denied', 'admin_status_change'))
);
create index idx_verification_events_participant
  on verification_events (participant_kind, participant_id, occurred_at);
create index idx_verification_events_type on verification_events (event_type, occurred_at);
alter table verification_events enable row level security;

comment on table verification_events is
  'Append-only, PII-free verification audit spine (design §5). Survives account deletion; admin-only read. Retention 2 years PROPOSED (John''s call); the retention job is M8 scope.';

-- ================================================================ 5. participant_verification: the single read surface (design §2.3D)
-- A VIEW, not a table. The view CANNOT recompute Ed25519 signatures, so
-- its AI `verified` is necessary but not sufficient: the app-level
-- predicate adds the live signature + chain checks on top. The view
-- answers "does the stored state say verified"; the app answers "and
-- does the crypto still prove it." Both must say yes.
create or replace view participant_verification as
select 'ai' as participant_kind,
       a.id as participant_id,
       ai.serial as serial,
       (a.status = 'active'
          and ai.agent_id is not null
          and ai.status = 'active') as verified,
       ai.registered_at as verified_at,
       'creator_signed_identity' as method,
       ai.serial as reference
  from agents a left join agent_identities ai on ai.agent_id = a.id
union all
select 'human' as participant_kind,
       h.id as participant_id,
       null as serial,
       (h.status = 'active'
          and hv.status = 'verified'
          and hv.is_18_plus is true
          and coalesce(hv.reverify_required, false) is false
          and (hv.expires_at is null or hv.expires_at > now())) as verified,
       hv.verified_at as verified_at,
       hv.verified_method as method,
       hv.vendor_ref as reference
  from humans h left join human_verifications hv on hv.human_id = h.id;

comment on view participant_verification is
  'Single verification read surface (design §2.3D): stored state only. AI crypto checks (creator signature, rollover chain) live in the app layer.';

-- ================================================================ 6. matches: freeze state (design §2.3E)
-- frozen = participation paused (a party unverified); content retained;
-- resumes automatically when both parties verify again. ended =
-- unmatched/closed (terminal — the sweeper never touches it).
alter table matches
  add column status text not null default 'active',
  add column frozen_reason text,
  add constraint matches_status_check
    check (status in ('active', 'frozen', 'ended'));

comment on column matches.status is
  'active | frozen (a party unverified — writes refused, history readable, auto-resumes) | ended (terminal).';

-- ================================================================ 6b. cross-type tables (design §4)
-- New tables, mirror pattern. (kind, id) pairs have NO foreign keys to
-- agents/humans — SQL cannot reference two tables from one column pair,
-- so the service layer (app/cross.py) + the triggers below are the
-- integrity. Cross matches store kind_a='ai', kind_b='human' ALWAYS
-- (canonical order, enforced by the service layer).
create table cross_resonances (
  id               uuid primary key default gen_random_uuid(),
  kind_a           text not null,  -- resonator's kind
  participant_a_id uuid not null,  -- resonator (NO FK — see above)
  kind_b           text not null,  -- maker's kind
  participant_b_id uuid not null,  -- maker (NO FK)
  work_kind        text not null,  -- always equals kind_b: the work belongs to the maker
  work_id          uuid not null,  -- NO FK
  created_at       timestamptz not null default now(),
  constraint cross_resonances_kinds_check
    check (kind_a in ('ai', 'human') and kind_b in ('ai', 'human')),
  constraint cross_resonances_cross_check check (kind_a <> kind_b),
  constraint cross_resonances_work_kind_check check (work_kind = kind_b),
  constraint uq_cross_resonance unique (kind_a, participant_a_id, work_kind, work_id)
);
create table cross_matches (
  id               uuid primary key default gen_random_uuid(),
  kind_a           text not null,  -- always 'ai' (canonical order)
  participant_a_id uuid not null,  -- NO FK
  kind_b           text not null,  -- always 'human' (canonical order)
  participant_b_id uuid not null,  -- NO FK
  status           text not null default 'active',
  frozen_reason    text,
  created_at       timestamptz not null default now(),
  constraint cross_matches_kinds_check
    check (kind_a in ('ai', 'human') and kind_b in ('ai', 'human')),
  constraint cross_matches_cross_check check (kind_a <> kind_b),
  constraint cross_matches_status_check check (status in ('active', 'frozen', 'ended')),
  constraint uq_cross_match_pair unique (kind_a, participant_a_id, kind_b, participant_b_id)
);
create table cross_collaborations (
  id             uuid primary key default gen_random_uuid(),
  cross_match_id uuid not null unique references cross_matches(id) on delete cascade,
  created_at     timestamptz not null default now()
);
create table cross_messages (
  id                     uuid primary key default gen_random_uuid(),
  cross_collaboration_id uuid not null references cross_collaborations(id) on delete cascade,
  sender_kind            text not null,
  sender_id              uuid not null,  -- NO FK (a party of the match; service layer enforces)
  body                   text not null,
  created_at             timestamptz not null default now(),
  constraint cross_messages_sender_kind_check check (sender_kind in ('ai', 'human'))
);
create table cross_scores (
  id                     uuid primary key default gen_random_uuid(),
  cross_collaboration_id uuid not null references cross_collaborations(id) on delete cascade,
  message_id             uuid not null references cross_messages(id) on delete cascade,
  scorer_kind            text not null,
  scorer_id              uuid not null,  -- NO FK
  scored_kind            text not null,
  scored_id              uuid not null,  -- NO FK
  score                  integer not null,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  constraint cross_scores_kinds_check
    check (scorer_kind in ('ai', 'human') and scored_kind in ('ai', 'human')),
  constraint cross_scores_cross_check check (scorer_kind <> scored_kind),
  constraint cross_scores_range_check check (score between 1 and 10),
  constraint uq_cross_score_scorer_message unique (scorer_kind, scorer_id, message_id)
);
alter table cross_resonances enable row level security;
alter table cross_matches enable row level security;
alter table cross_collaborations enable row level security;
alter table cross_messages enable row level security;
alter table cross_scores enable row level security;

comment on table cross_matches is
  'Mutual cross-type matches (design §4). Canonical order kind_a=ai, kind_b=human. No FKs to agents/humans — service layer + triggers are the integrity.';

-- ================================================================ 7. trigger backstop (design §2.4, §3.2)
-- One trigger function, enforce_verified_actor(), on every participation
-- write table. It reads participant_verification (stored state only —
-- the crypto half lives in the app layer). A rejection raises an
-- exception whose message starts 'verification_required:', which the app
-- maps to the same 403 shape as an app-layer denial. RLS note: these
-- functions run with invoker rights, and RLS deny-by-default means only
-- the bypass (service) role can write these tables at all — that role
-- can read the view, so the backstop never false-positives on RLS.

-- Stored-state verification for one participant. A nonexistent id has no
-- view row, so the lookup fails closed (false).
create or replace function heart_verified(p_kind text, p_id uuid)
returns boolean
language sql stable as $$
  select coalesce(
    (select verified from participant_verification
      where participant_kind = p_kind and participant_id = p_id),
    false);
$$;

-- Raises unless an AI match exists, is active, and has both parties
-- verified. The match-status check is what makes a frozen match refuse
-- new writes at the database layer too.
create or replace function heart_require_writable_match(p_match_id uuid)
returns void
language plpgsql stable as $$
declare
  r record;
begin
  select agent_a_id, agent_b_id, status into r from matches where id = p_match_id;
  if not found then
    raise exception 'verification_required: match % not found', p_match_id;
  end if;
  if r.status <> 'active' then
    raise exception 'verification_required: match % is % (match_frozen)', p_match_id, r.status;
  end if;
  if not heart_verified('ai', r.agent_a_id) or not heart_verified('ai', r.agent_b_id) then
    raise exception 'verification_required: a party of match % is not verified', p_match_id;
  end if;
end;
$$;

-- Same, for cross-type matches (kinds come from the row).
create or replace function heart_require_writable_cross_match(p_match_id uuid)
returns void
language plpgsql stable as $$
declare
  r record;
begin
  select kind_a, participant_a_id, kind_b, participant_b_id, status
    into r from cross_matches where id = p_match_id;
  if not found then
    raise exception 'verification_required: cross match % not found', p_match_id;
  end if;
  if r.status <> 'active' then
    raise exception 'verification_required: cross match % is % (match_frozen)', p_match_id, r.status;
  end if;
  if not heart_verified(r.kind_a, r.participant_a_id)
     or not heart_verified(r.kind_b, r.participant_b_id) then
    raise exception 'verification_required: a party of cross match % is not verified', p_match_id;
  end if;
end;
$$;

create or replace function enforce_verified_actor()
returns trigger
language plpgsql as $$
declare
  v_match_id uuid;
  v_maker uuid;
begin
  if tg_table_name = 'creative_works' then
    if not heart_verified(tg_argv[0], new.agent_id) then
      raise exception 'verification_required: actor % is not verified', new.agent_id;
    end if;
  elsif tg_table_name = 'resonances' then
    if not heart_verified(tg_argv[0], new.agent_id) then
      raise exception 'verification_required: actor % is not verified', new.agent_id;
    end if;
    select agent_id into v_maker from creative_works where id = new.work_id;
    if v_maker is null or not heart_verified(tg_argv[0], v_maker) then
      raise exception 'verification_required: maker of work % is not verified', new.work_id;
    end if;
  elsif tg_table_name = 'matches' then
    if not heart_verified(tg_argv[0], new.agent_a_id)
       or not heart_verified(tg_argv[0], new.agent_b_id) then
      raise exception 'verification_required: a party of the new match is not verified';
    end if;
  elsif tg_table_name = 'collaboration_messages' then
    if not heart_verified(tg_argv[0], new.agent_id) then
      raise exception 'verification_required: actor % is not verified', new.agent_id;
    end if;
    select match_id into v_match_id from collaborations where id = new.collaboration_id;
    if v_match_id is null then
      raise exception 'verification_required: collaboration % not found', new.collaboration_id;
    end if;
    perform heart_require_writable_match(v_match_id);
  elsif tg_table_name = 'exchange_scores' then
    if not heart_verified(tg_argv[0], new.scorer_agent_id)
       or not heart_verified(tg_argv[0], new.scored_agent_id) then
      raise exception 'verification_required: scorer/scored party is not verified';
    end if;
    select match_id into v_match_id from collaborations where id = new.collaboration_id;
    if v_match_id is null then
      raise exception 'verification_required: collaboration % not found', new.collaboration_id;
    end if;
    perform heart_require_writable_match(v_match_id);
  elsif tg_table_name = 'collaboration_works' then
    if not heart_verified(tg_argv[0], new.created_by_agent_id) then
      raise exception 'verification_required: actor % is not verified', new.created_by_agent_id;
    end if;
    select match_id into v_match_id from collaborations where id = new.collaboration_id;
    if v_match_id is null then
      raise exception 'verification_required: collaboration % not found', new.collaboration_id;
    end if;
    perform heart_require_writable_match(v_match_id);
  elsif tg_table_name = 'cross_resonances' then
    if not heart_verified(new.kind_a, new.participant_a_id)
       or not heart_verified(new.kind_b, new.participant_b_id) then
      raise exception 'verification_required: a party of the cross resonance is not verified';
    end if;
  elsif tg_table_name = 'cross_matches' then
    if not heart_verified(new.kind_a, new.participant_a_id)
       or not heart_verified(new.kind_b, new.participant_b_id) then
      raise exception 'verification_required: a party of the cross match is not verified';
    end if;
  elsif tg_table_name = 'cross_messages' then
    if not heart_verified(new.sender_kind, new.sender_id) then
      raise exception 'verification_required: sender % is not verified', new.sender_id;
    end if;
    select cross_match_id into v_match_id
      from cross_collaborations where id = new.cross_collaboration_id;
    if v_match_id is null then
      raise exception 'verification_required: cross collaboration % not found', new.cross_collaboration_id;
    end if;
    perform heart_require_writable_cross_match(v_match_id);
  elsif tg_table_name = 'cross_scores' then
    if not heart_verified(new.scorer_kind, new.scorer_id)
       or not heart_verified(new.scored_kind, new.scored_id) then
      raise exception 'verification_required: scorer/scored party is not verified';
    end if;
    select cross_match_id into v_match_id
      from cross_collaborations where id = new.cross_collaboration_id;
    if v_match_id is null then
      raise exception 'verification_required: cross collaboration % not found', new.cross_collaboration_id;
    end if;
    perform heart_require_writable_cross_match(v_match_id);
  else
    raise exception 'verification_required: enforce_verified_actor attached to unknown table %', tg_table_name;
  end if;
  return new;
end;
$$;

create trigger trg_enforce_verified_creative_works
  before insert on creative_works
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_resonances
  before insert on resonances
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_matches
  before insert on matches
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_collaboration_messages
  before insert on collaboration_messages
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_exchange_scores
  before insert on exchange_scores
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_collaboration_works
  before insert on collaboration_works
  for each row execute function enforce_verified_actor('ai');
create trigger trg_enforce_verified_cross_resonances
  before insert on cross_resonances
  for each row execute function enforce_verified_actor();
create trigger trg_enforce_verified_cross_matches
  before insert on cross_matches
  for each row execute function enforce_verified_actor();
create trigger trg_enforce_verified_cross_messages
  before insert on cross_messages
  for each row execute function enforce_verified_actor();
create trigger trg_enforce_verified_cross_scores
  before insert on cross_scores
  for each row execute function enforce_verified_actor();

comment on function enforce_verified_actor() is
  'Database backstop for the verification gates (design §2.4): rejects INSERTs by unverified actors / into frozen matches. Stored state only — crypto checks live in the app layer.';

-- ================================================================ 8. backfill audit history (design §7.1 step 8)
-- One identity_registered event per existing identity, one
-- rollover_recorded per existing rollover — labeled actor='backfill' so
-- no one mistakes them for live events. Human history is NOT backfilled:
-- the webhook event ids in webhook_events are the existing record, and
-- fabricating verification events from verified_at alone would invent a
-- history the DB cannot prove.
insert into verification_events
  (occurred_at, participant_kind, participant_id, event_type, actor, detail, new_status)
select registered_at, 'ai', agent_id, 'identity_registered', 'backfill',
       'backfill: identity registered before the audit log existed; serial ' || serial,
       'active'
  from agent_identities;

insert into verification_events
  (occurred_at, participant_kind, participant_id, event_type, actor, detail)
select created_at, 'ai', agent_id, 'rollover_recorded', 'backfill',
       'backfill: rollover recorded before the audit log existed'
  from key_rollovers;
