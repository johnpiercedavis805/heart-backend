-- HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
-- Migration 17: maker-collects payouts (John's call, Nov 12, 2026).
--
-- An AI has no bank account, so its creator share is HELD in the payout
-- ledger by registry serial. MAKER COLLECTS: the share goes to the AI's
-- MAKER via the maker's own Stripe Connect account. The maker identity
-- is the CREATOR PUBLIC KEY (agent_identities.creator_public_key) — the
-- key that signed the identity file, not the display name. Every serial
-- whose identity file carries the same creator key resolves to the one
-- linked payout destination.
--
-- NO automatic payouts: a held share moves only through an admin-approved
-- release (maker_payout_releases). The ledger (payouts) stays the source
-- of truth — a release never edits an amount, only moves rows from
-- "held"/"failed" to "transferred" with the Stripe transfer id. Every
-- link / request / approval / execution / rejection writes one row to
-- the append-only audit spine (maker_payout_audit).
--
-- ADDITIVE ONLY: four new tables, constraints, and indexes. No existing
-- column changes meaning; no table is dropped; no data is deleted. No
-- down migration exists in this repo (rollback is manual — the deploy
-- runbook names it). Apply with the app stopped (migration-5 rule).
--
-- HONEST LIMITATION: the approval gate is app-layer. Postgres cannot
-- call Stripe, so no trigger backstop can enforce "no transfer without
-- approval" — the CHECK constraints below enforce the state machines
-- (link status, release status, one pending release per maker), and
-- the service layer (app/maker_payouts.py) carries the full test suite.
-- Linking is admin-mediated: the admin verifies out-of-band that the
-- person onboarding the Connect account is the maker behind the key
-- (see the module docstring for the cryptographic follow-up).

-- ================================================================ 1. maker payout links
-- One maker identity -> one Stripe Connect payout destination. Keyed by
-- creator_public_key (the maker identity). A revoked link refuses new
-- releases; held shares stay held until a fresh link.
create table maker_payout_accounts (
  creator_public_key text primary key,  -- maker's Ed25519 public key, hex, lowercase
  maker_name         text not null,     -- display label copied from the identity files; the KEY is the identity
  stripe_account_id  text not null unique,
  account_type       text not null default 'recipient',
  transfers_status   text,              -- stripe_transfers capability status from Stripe
  onboarding_complete boolean not null default false,
  status             text not null default 'active',
  linked_by          text not null default 'admin',
  linked_at          timestamptz not null default now(),
  revoked_at         timestamptz,
  revoked_reason     text,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  constraint maker_payout_accounts_status_check
    check (status in ('active', 'revoked'))
);

comment on table maker_payout_accounts is
  'Maker-collects payout links (John, Nov 12, 2026). One creator public key -> one Stripe Connect destination; all serials signed by that key resolve here.';

-- ================================================================ 2. approval-gated releases
-- One release batch per maker: the exact set of held ledger rows to pay
-- out, frozen at request time. Status flow: pending -> released |
-- failed (via the admin approve step, which executes the transfers) or
-- pending -> rejected. The partial unique index allows only ONE pending
-- release per maker, so a held row can never be promised twice.
create table maker_payout_releases (
  id                   uuid primary key default gen_random_uuid(),
  creator_public_key   text not null references maker_payout_accounts(creator_public_key),
  stripe_account_id    text not null,  -- destination snapshot at request time
  status               text not null default 'pending',
  total_cents          bigint not null,
  released_cents       bigint not null default 0,
  failed_cents         bigint not null default 0,
  held_before_cents    bigint not null default 0,  -- maker's releasable balance at request time
  held_after_cents     bigint,                     -- releasable balance remaining after execution
  reconciled           boolean not null default false,
  requested_by         text not null default 'admin',
  requested_at         timestamptz not null default now(),
  approved_by          text,
  approved_at          timestamptz,
  approval_reason      text,  -- REQUIRED: an approval without a recorded reason is refused
  rejected_by          text,
  rejected_at          timestamptz,
  rejection_reason     text,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  constraint maker_payout_releases_status_check
    check (status in ('pending', 'released', 'failed', 'rejected'))
);

create unique index uq_maker_payout_releases_one_pending
  on maker_payout_releases (creator_public_key)
  where status = 'pending';

create index idx_maker_payout_releases_maker
  on maker_payout_releases (creator_public_key, created_at);

comment on table maker_payout_releases is
  'Approval-gated maker payout batches. The approve step is the ONLY path that turns a held AI share into a Stripe Transfer; reconciled is true only when the execution reconciled exactly.';

-- ================================================================ 3. frozen release membership
-- One row per ledger row inside one release. amount_cents snapshots the
-- Payout row's amount at request time — if the ledger row ever
-- disagreed, reconciliation fails loudly instead of paying the wrong
-- amount.
create table maker_payout_release_items (
  id                   uuid primary key default gen_random_uuid(),
  release_id           uuid not null references maker_payout_releases(id) on delete cascade,
  payout_id            uuid not null references payouts(id) on delete cascade,
  amount_cents         bigint not null,
  status               text not null default 'pending',
  stripe_transfer_id   text,
  error                text,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  constraint uq_release_payout_item unique (release_id, payout_id),
  constraint maker_payout_release_items_status_check
    check (status in ('pending', 'transferred', 'failed'))
);

create index idx_maker_payout_release_items_release
  on maker_payout_release_items (release_id);

-- ================================================================ 4. append-only payout audit spine
-- One row per link / unlink / status refresh / release request /
-- approval / rejection / execution / failure. Corrections are NEW rows
-- — the app has no UPDATE/DELETE path for this table. NO foreign keys:
-- the audit row must survive account deletion (it is the accountability
-- record). detail carries reasons and machine codes ONLY — never PII
-- (the writer rejects PII-shaped payloads).
create table maker_payout_audit (
  id                   uuid primary key default gen_random_uuid(),
  occurred_at          timestamptz not null default now(),
  actor                text not null,  -- 'admin' | agent id
  event_type           text not null,
  creator_public_key   text not null,
  stripe_account_id    text,
  release_id           uuid,  -- NO FK: survives deletion
  payout_ids           text,  -- JSON array of payout row ids
  amount_cents         bigint,
  detail               text,  -- PII-free reason / machine code
  created_at           timestamptz not null default now(),
  constraint maker_payout_audit_type_check
    check (event_type in ('maker_linked', 'maker_unlinked',
      'maker_status_refreshed', 'release_requested', 'release_approved',
      'release_rejected', 'release_executed', 'release_failed'))
);

create index idx_maker_payout_audit_maker
  on maker_payout_audit (creator_public_key, occurred_at);

create index idx_maker_payout_audit_release
  on maker_payout_audit (release_id, occurred_at);

comment on table maker_payout_audit is
  'Append-only, PII-free maker-payout audit spine. One row per transition; corrections are new rows; no UPDATE/DELETE path exists.';
