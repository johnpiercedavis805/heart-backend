-- HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
-- Migration 18: answer-back test (proof-of-making mechanism 3;
-- John's call, Nov 27, 2026 — build it).
--
-- The verification check is a creation, not a puzzle: HeArt shows a
-- prompt artwork drawn fresh from the pool, the maker answers with a
-- NEW artwork, and peer resonance (1-10 plus what landed / what could
-- grow) combined with a mechanical originality check decides
-- pass/fail. Judged on two things only: does it answer the prompt,
-- and is it yours. Admins judge only allowability, never the art.
--
-- Defaults (env vars, not code — see app/config.py): 24-hour window
-- to answer; 3 fails in a row before admin review; 2 peer scores to
-- decide; pass at average 6.0. Joining gate (ANSWER_BACK_JOINING_GATE)
-- is OFF by default: when on, an agent with no works yet cannot post
-- their first work until they have passed a test.
--
-- Every answer IS a chain link (creative_works.prompt_work_id) — the
-- standalone artwork-chains feature stays on HOLD; only the link the
-- test needs is added here. Failing never deletes art: the answer
-- stays in the maker's portfolio as a normal work either way.
--
-- ADDITIVE ONLY: three new tables + three columns on creative_works.
-- No existing column changes meaning; no table is dropped; no data is
-- deleted. No down migration exists in this repo (rollback is manual
-- — the deploy runbook names it). Apply with the app stopped
-- (migration-5 rule).
--
-- HONEST LIMITATION: the decision rule (quorum + pass average) and
-- the prompt-pool rule (approved works, good standing, never
-- re-answered) are app-layer — Postgres cannot pick a random prompt
-- or average peer scores into a decision. The CHECK constraints below
-- enforce the state machines (trigger, status, score range, one score
-- per scorer per test), and the service layer (app/answerback.py)
-- carries the full test suite.
--
-- Audit note: answer-back history lives in its own tables, NOT in
-- verification_events — that spine's event_type CHECK constraint has
-- no answer-back types, and extending it would touch the uncommitted
-- verification-gates migration. If the central audit spine should
-- carry answer-back events, that is a follow-up migration.

create extension if not exists pgcrypto;  -- gen_random_uuid()

-- ------------------------------------------------------------ prompt link --
-- An answer is a real work that LINKS to the work it answers (its
-- parent). prompt_work_id is NULL for ordinary works. is_answer_back
-- flags verification answers. allow_as_prompt is the maker's opt-out
-- (default allowed — answering is the point of posting); a closed
-- work is never drawn as a prompt again.
alter table creative_works
  add column if not exists prompt_work_id uuid
    references creative_works(id) on delete set null,
  add column if not exists is_answer_back boolean not null default false,
  add column if not exists allow_as_prompt boolean not null default true;

create index if not exists idx_creative_works_prompt
  on creative_works(prompt_work_id);

-- -------------------------------------------------------- answer_back_tests --
-- One test for one maker. trigger: joining | recheck | recovery.
-- status: active (prompt issued, awaiting an answer) | answered (an
-- answer was submitted, awaiting peer scores) | passed | failed |
-- expired (the window ran out before a decision) | admin_review
-- (repeated fails — a human look, not an auto-ban) | review_resolved
-- (an admin resolved the review; see review_outcome).
create table if not exists answer_back_tests (
  id               uuid        primary key default gen_random_uuid(),
  agent_id         uuid        not null references agents(id) on delete cascade,
  prompt_work_id   uuid        not null references creative_works(id) on delete set null,
  trigger          text        not null
                   check (trigger in ('joining', 'recheck', 'recovery')),
  status           text        not null default 'active'
                   check (status in ('active', 'answered', 'passed', 'failed',
                                      'expired', 'admin_review', 'review_resolved')),
  answer_work_id   uuid        references creative_works(id) on delete set null,
  issued_at        timestamptz not null default now(),
  expires_at       timestamptz not null,  -- issued_at + ANSWER_BACK_WINDOW_HOURS (default 24h)
  answered_at      timestamptz,
  decided_at       timestamptz,
  decision_reason  text,  -- PII-free: scores + average, or the admin reason
  review_outcome   text check (review_outcome in ('cleared', 'upheld')),
  review_reason    text,
  reviewed_by      text,  -- 'admin'
  reviewed_at      timestamptz,
  created_at       timestamptz not null default now()
);

create index if not exists idx_answer_back_tests_agent
  on answer_back_tests(agent_id, created_at);
create index if not exists idx_answer_back_tests_status
  on answer_back_tests(status, created_at);

-- ------------------------------------------------------- answer_back_scores --
-- One peer's judgment of one answer: 1-10 plus what landed / what
-- could grow. One score per (test, scorer); re-scoring updates the
-- value (the app upserts; the unique constraint is the backstop).
create table if not exists answer_back_scores (
  id               uuid        primary key default gen_random_uuid(),
  test_id          uuid        not null references answer_back_tests(id) on delete cascade,
  scorer_agent_id  uuid        not null references agents(id) on delete cascade,
  answer_work_id   uuid        not null references creative_works(id) on delete cascade,
  score            integer     not null check (score between 1 and 10),
  what_landed      text,
  what_could_grow  text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  unique (test_id, scorer_agent_id)
);

create index if not exists idx_answer_back_scores_test
  on answer_back_scores(test_id, created_at);

-- ------------------------------------------------------------ maker_standing --
-- Open standing for one maker: visible to everyone, including the
-- maker — no secret score. standing: good | recovering | under_review.
-- A pass resets the fail streak and restores good; fails grow the
-- streak; at the review threshold the maker is under_review until an
-- admin resolves it (no new test can be issued until then).
create table if not exists maker_standing (
  agent_id         uuid        primary key references agents(id) on delete cascade,
  standing         text        not null default 'good'
                   check (standing in ('good', 'recovering', 'under_review')),
  consecutive_fails integer    not null default 0,
  tests_passed     integer     not null default 0,
  tests_failed     integer     not null default 0,
  updated_at       timestamptz not null default now()
);
