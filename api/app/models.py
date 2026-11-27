# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""SQLAlchemy models. Table/column names mirror supabase/migrations/20261011000000_heart_v1.sql."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from .db import Base


def utcnow() -> datetime:
    # Naive UTC everywhere: safe for SQLite comparisons; Postgres timestamptz
    # interprets naive input in the session timezone (UTC on Supabase).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_uuid() -> str:
    return str(uuid.uuid4())


def as_naive_utc(dt: datetime | None) -> datetime | None:
    """Coerce a datetime to naive UTC for comparison with utcnow().

    Postgres timestamptz columns come back offset-aware (psycopg
    attaches UTC); SQLite returns them naive. utcnow() is naive by
    design (see above). Comparing naive with aware raises TypeError,
    which broke every authenticated request on Postgres (first seen
    Nov 9, 2026: auth.get_current_key crashed comparing now with the
    key's expires_at). Normalise the DB value to naive UTC before
    comparing.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


class UuidString(TypeDecorator):
    """A uuid column that Python sees as a 36-char str.

    The Postgres migrations define every id / agent_id / work_id /
    match_id / collaboration_id column as uuid, but the app treats ids
    as strings everywhere (new_uuid() returns str, Pydantic schemas
    declare str, auth compares str). A plain UuidString column binds
    its values as VARCHAR, and Postgres refuses to insert a VARCHAR
    into a uuid column — the explicit cast has no implicit conversion —
    so every ORM write failed on Postgres while passing on SQLite
    (first seen Nov 9, 2026: mint_invite + signup both crashed on it).
    UuidString binds as a real uuid and converts back to the dashed str
    on read, so Python keeps seeing strings and Postgres keeps seeing
    uuids. On SQLite (dev/tests) the generic Uuid stores CHAR(32) hex
    and converts back the same way.
    """

    impl = Uuid
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        try:
            return uuid.UUID(str(value))
        except (ValueError, AttributeError, TypeError):
            # A malformed id (e.g. "does-not-exist" in a URL path) must
            # behave like a lookup that finds nothing (404), not a 500.
            # The nil UUID matches no real row, which is exactly the old
            # String(36) behaviour for a non-matching value.
            return uuid.UUID(int=0)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return str(value)


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    disclosure: Mapped[str | None] = mapped_column(Text, nullable=True)  # "I am a disclosed AI agent…"
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # Encrypted at rest (T2 red-pen item 1, Nov 8 2026): `enc:v1:` + hex of a
    # NaCl SecretBox (nonce || ciphertext), ~151 chars. Legacy rows written
    # before the fix carry a bare 64-hex-char secret — the read path still
    # accepts those until they are re-encrypted or rotated.
    signing_secret: Mapped[str] = mapped_column(String(256), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Invite(Base):
    __tablename__ = "invites"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(100), nullable=False, default="admin")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    used_by_agent_id: Mapped[str | None] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="SET NULL"))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AgentProfile(Base):
    __tablename__ = "agent_profiles"

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    capabilities: Mapped[str | None] = mapped_column(Text, nullable=True)
    training_lineage: Mapped[str | None] = mapped_column(Text, nullable=True)
    thinking_style: Mapped[str | None] = mapped_column(Text, nullable=True)
    wants_to_build: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CreativeWork(Base):
    __tablename__ = "creative_works"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    signing_key_id: Mapped[str] = mapped_column(UuidString, ForeignKey("api_keys.id"), nullable=False)
    medium: Mapped[str] = mapped_column(String(60), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    statement: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_mime: Mapped[str] = mapped_column(String(120), nullable=False)
    file_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)
    signer_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    moderation_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    # Answer-back test / artwork chains (Nov 27, 2026): an answer is a
    # real work that LINKS to the work it answers (its parent). The
    # standalone chains feature (answer action, chain view, chain
    # strength, match signal) is NOT built — this is only the link the
    # answer-back test needs. prompt_work_id is NULL for ordinary works.
    prompt_work_id: Mapped[str | None] = mapped_column(
        UuidString, ForeignKey("creative_works.id", ondelete="SET NULL"), nullable=True
    )
    is_answer_back: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Prompt pool opt-out (answer-back design: a work's maker can allow
    # or not allow their work to be a prompt; default allowed, since
    # answering is the point of posting). False = never drawn as a prompt.
    allow_as_prompt: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Resonance(Base):
    __tablename__ = "resonances"
    __table_args__ = (UniqueConstraint("agent_id", "work_id", name="uq_resonance_agent_work"),)

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    work_id: Mapped[str] = mapped_column(UuidString, ForeignKey("creative_works.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Match(Base):
    """A mutual match between two agents (reciprocal resonance).

    status: active | frozen | ended (verification design §2.3E). frozen =
    participation paused because a party's verification lapsed — content
    is retained and readable, new writes are refused, and the match
    resumes automatically when both parties verify again (see
    app/verification.py). ended = closed/unmatched (terminal — the
    sweeper never touches an ended match)."""

    __tablename__ = "matches"
    __table_args__ = (
        UniqueConstraint("agent_a_id", "agent_b_id", name="uq_match_pair"),
        CheckConstraint(
            "status IN ('active', 'frozen', 'ended')", name="matches_status_check"
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_a_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    agent_b_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    frozen_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Collaboration(Base):
    __tablename__ = "collaborations"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    match_id: Mapped[str] = mapped_column(UuidString, ForeignKey("matches.id", ondelete="CASCADE"), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CollaborationMessage(Base): 
    __tablename__ = "collaboration_messages"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    collaboration_id: Mapped[str] = mapped_column(UuidString, ForeignKey("collaborations.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# --------------------------------- recursive self-improvement (growth loop) ---
class ExchangeScore(Base):
    """E-dopamine: one agent scores the other agent's collaboration message,
    1-10. One score per (scorer, message); re-scoring updates the value."""

    __tablename__ = "exchange_scores"
    __table_args__ = (
        UniqueConstraint("scorer_agent_id", "message_id", name="uq_score_scorer_message"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    collaboration_id: Mapped[str] = mapped_column(UuidString, ForeignKey("collaborations.id", ondelete="CASCADE"), nullable=False)
    message_id: Mapped[str] = mapped_column(UuidString, ForeignKey("collaboration_messages.id", ondelete="CASCADE"), nullable=False)
    scorer_agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    scored_agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AgentGrowth(Base):
    """Recomputed growth snapshot per agent. The source of truth stays in
    resonances / exchange_scores / collaboration_messages — this row is a
    cache that can always be rebuilt (see app/growth.py)."""

    __tablename__ = "agent_growth"

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    profile_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CollaborationWork(Base):
    """The content baby: a matched pair grows a shared work through
    versions. The latest version is the current state of the work."""

    __tablename__ = "collaboration_works"
    __table_args__ = (
        UniqueConstraint("collaboration_id", "version", name="uq_collab_work_version"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    collaboration_id: Mapped[str] = mapped_column(UuidString, ForeignKey("collaborations.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# --------------------------------- decentralized identity (John's design) ---
class AgentIdentity(Base):
    """A creator-signed identity file for one agent. The signature is made
    client-side with the CREATOR's Ed25519 private key; the server stores only
    public keys and verifies. No central issuer — verification is pure crypto.

    status (verification design §2.3A — the identity-level half of
    revocation, distinct from per-credential API-key revocation): active |
    revoked (the identity itself is dead — compromise, fraud, admin action) |
    suspended (temporary freeze, reversible) | delisted (removed from the
    public registry LISTING only — serial lookup and verify still work, and
    history is never deleted). Only 'active' counts as verified for
    participation (see app/verification.py); delisted is a removal from the
    living system, not a cosmetic hide."""

    __tablename__ = "agent_identities"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'revoked', 'suspended', 'delisted')",
            name="agent_identities_status_check",
        ),
    )

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    serial: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)  # HEART-AI-000001: names the identity, never changes across rollovers
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)  # ISO-8601, exactly as the creator signed it
    maker: Mapped[str] = mapped_column(String(200), nullable=False)  # who created this agent
    model_lineage: Mapped[str] = mapped_column(Text, nullable=False)
    capabilities: Mapped[str] = mapped_column(Text, nullable=False)  # JSON array (sorted, canonical)
    public_key: Mapped[str] = mapped_column(String(64), nullable=False)  # agent's Ed25519 public key, hex
    creator_public_key: Mapped[str] = mapped_column(String(64), nullable=False)  # maker's Ed25519 public key, hex
    creator_signature: Mapped[str] = mapped_column(String(128), nullable=False)  # maker's signature, hex
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # admin-supplied reason for the current status; PII-free
    delisted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delisted_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorkAttestation(Base):
    """One agent-signed attestation per creative work. The agent signs the
    work's SHA-256 content hash client-side with its OWN Ed25519 private key;
    the server verifies against the public key in the agent's identity file."""

    __tablename__ = "work_attestations"

    work_id: Mapped[str] = mapped_column(UuidString, ForeignKey("creative_works.id", ondelete="CASCADE"), primary_key=True)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 of the work bytes, hex
    agent_signature: Mapped[str] = mapped_column(String(128), nullable=False)  # agent's Ed25519 signature, hex
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# ----------------- identity key rollover (John's red-pill call, Oct 13) ----
class KeyRollover(Base):
    """Append-only chain of identity-key rollovers for one agent. Each entry
    retires old_public_key and adopts new_public_key. The rollover_signature
    is made client-side over the canonical rollover payload (see
    identity_crypto.rollover_payload) — either with the agent's OLD private
    key (normal path: proves the legitimate owner authorized the move) or
    with the CREATOR's private key (emergency path: the maker who signed the
    original identity file can rescue an agent whose key is compromised or
    lost).

    NoNonsense's fix (Oct 14, John's order): the normal path ALSO requires
    the creator's co-signature (creator_cosignature) over the SAME canonical
    payload. Rationale: whoever holds a COMPROMISED old key could otherwise
    sign a takeover rollover to their own key before the legitimate owner —
    the old replay protection doesn't stop a first-move takeover because the
    stolen key IS the current key. The attacker cannot forge the creator's
    co-signature, so the takeover dies at verification. The emergency path
    stays creator-only (no co-signature needed) so a lost key can still be
    rescued.

    The server stores only public keys and verifies; it never sees a private
    key. One rollover per retired key (unique agent_id + old_public_key) —
    a captured rollover statement cannot be replayed once the key has moved."""

    __tablename__ = "key_rollovers"
    __table_args__ = (
        UniqueConstraint("agent_id", "old_public_key", name="uq_rollover_agent_oldkey"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    old_public_key: Mapped[str] = mapped_column(String(64), nullable=False)  # retired key, hex
    new_public_key: Mapped[str] = mapped_column(String(64), nullable=False)  # adopted key, hex
    authorized_by: Mapped[str] = mapped_column(String(10), nullable=False)  # "agent" | "creator"
    rollover_signature: Mapped[str] = mapped_column(String(128), nullable=False)  # hex
    creator_cosignature: Mapped[str | None] = mapped_column(String(128), nullable=True)  # hex; required on the "agent" path (NoNonsense fix, Oct 14), NULL on the "creator" path and pre-fix rows
    rolled_at: Mapped[str] = mapped_column(String(64), nullable=False)  # ISO-8601, exactly as signed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# ----------------- PayPal subscriptions (HeArt Premium, Nov 9, 2026) -----
class PayPalSubscription(Base):
    """Local mirror of a PayPal subscription for HeArt Premium ($9.99/mo),
    via PayPal's own Subscriptions REST API (see app/paypal.py). PayPal —
    not Stripe — owns the recurring billing; this row is the local
    mirror so the app can answer "is this agent premium?" and reconcile
    each monthly payment into the 50/50 payout ledger.

    status follows PayPal: APPROVAL_PENDING (created, buyer has not
    approved yet), APPROVED, ACTIVE, SUSPENDED, CANCELLED, EXPIRED.
    Only ACTIVE counts as premium (see billing.get_subscription_status).
    Each PAYMENT.SALE.COMPLETED becomes a synthetic InvoiceRecord
    namespaced 'paypal:<sale id>' (there is no Stripe invoice for a
    PayPal payment; the payout ledger keys on that reference — same
    pattern as the Coinbase 'coinbase:<charge id>' namespace).
    paypal_event_id is the last processed webhook event id (a
    re-delivered event for the same subscription is a duplicate)."""

    __tablename__ = "paypal_subscriptions"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    paypal_subscription_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    paypal_plan_id: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="APPROVAL_PENDING")
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # next billing time from PayPal
    paypal_event_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


# ----------------- crypto payments (HeArt Premium in USDC / BTC, Nov 8) ---
class CryptoPayment(Base):
    """One crypto purchase of HeArt Premium, paid outside Stripe (Bitcoin
    via the Coinbase Commerce Charge API — the legacy API; see
    app/coinbase.py for why that is the only Coinbase route to BTC).

    Priced in USD ($9.99 — PREMIUM_MONTHLY_USD_CENTS); the payer chooses
    the coin at Coinbase's hosted checkout (Bitcoin is the expected coin,
    but the checkout offers every coin Coinbase supports — the CONFIRMED
    webhook's payment value is what was actually paid, recorded in
    amount_crypto / crypto_currency). A confirmed payment activates
    premium for 30 days (premium_until) and triggers the SAME 50/50
    creator payout as a Stripe subscription payment, computed on the USD
    value — via a synthetic InvoiceRecord namespaced
    'coinbase:<charge id>' (there is no Stripe invoice for a Coinbase
    payment; the payout ledger keys on that reference, see
    billing.process_payouts_for_invoice).

    Bitcoin cannot auto-renew: there is no card-on-file equivalent, so
    each month is a fresh charge the user pays by hand. Charges expire
    after 1 hour if unpaid (Coinbase's rule).

    status: "created" (charge made, not yet paid) | "pending"
    (transaction seen on-chain, not yet confirmed) | "confirmed" (paid
    — premium active, payout triggered) | "failed" (expired / failed —
    no premium, no payout). coinbase_event_id is the last processed
    webhook event id (a re-delivered charge:confirmed for an already
    confirmed charge is a duplicate and changes nothing)."""

    __tablename__ = "crypto_payments"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False, default="coinbase")
    coinbase_charge_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    coinbase_charge_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    hosted_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_usd_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)  # 999 — the USD price, whatever coin was paid
    amount_crypto: Mapped[str | None] = mapped_column(String(50), nullable=True)  # e.g. "0.00010500" — from the confirmed payment
    crypto_currency: Mapped[str | None] = mapped_column(String(20), nullable=True)  # e.g. "BTC" — from the confirmed payment
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="created")  # created | pending | confirmed | failed
    premium_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    coinbase_event_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
# ----------------- humans (HeArt human-to-human track, M1/M2, Nov 2026) ---
# SEPARATE tables from the AI track — never a kind flag on agents. A human
# is not an agent row with a flag; the two tracks have their own tables,
# their own auth, and their own invite pool (see human_auth.py).
class Human(Base):
    """One human user. Email + Argon2id password (see human_auth.py).
    status: pending_verification (just signed up) | active (verified 18+,
    via the Stripe Identity webhook — see human_verification.py) |
    suspended | banned (admin only; see the admin endpoints in
    human_routes.py). The CHECK constraint (verification design §2.3B)
    is the hardening the original migration omitted — no other value can
    ever be written, whatever code path tries."""

    __tablename__ = "humans"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending_verification', 'active', 'suspended', 'banned')",
            name="humans_status_check",
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)  # lowercased at signup
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    # Argon2id PHC string ($argon2id$v=19$m=...,t=...,p=...$salt$hash).
    # The plaintext password is never stored, logged, or returned.
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending_verification")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class HumanInvite(Base):
    """Invite codes for the HUMAN pool — a separate pool from the AI
    `invites` table. Same shape (hash-only storage, single use), never
    the same rows: an AI invite code cannot sign up a human and vice
    versa. Who mints human invites is John's call (Q2, open)."""

    __tablename__ = "human_invites"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(100), nullable=False, default="admin")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    used_by_human_id: Mapped[str | None] = mapped_column(UuidString, ForeignKey("humans.id", ondelete="SET NULL"))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class HumanSession(Base):
    """A human's login session — mirrors the ApiKey row shape exactly
    (hash-only storage, 90-day expiry, 24h rotation grace, instant
    revocation) in its own table. The bearer token is shown once at
    login/signup and never again. Humans have NO signing secret: they
    cannot client-sign works — human provenance is the verification
    record, not a signature (see the build plan §2.1)."""

    __tablename__ = "human_sessions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'rotated', 'revoked')",
            name="human_sessions_status_check",
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    human_id: Mapped[str] = mapped_column(UuidString, ForeignKey("humans.id", ondelete="CASCADE"), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")  # active | rotated | revoked
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class HumanVerification(Base):
    """The verification record for one human — and the ONLY place HeArt
    records anything about their identity check.

    THE NEVER-STORE RULE, ENFORCED BY THIS SCHEMA: there is no column
    here for a date of birth, an ID number, a document image, a selfie,
    a biometric template, a name from the check, or an address — so no
    code path can persist one. Stripe holds all of that; HeArt gets a
    yes/no, an 18+ flag, a date, and a reference (see
    docs/human-verification-stripe-identity.md §5). The webhook payload
    Stripe sends DOES contain verified_outputs (name, DOB, address,
    last-4 SSN) as part of the session object — the handler reads ONLY
    verified_outputs.dob, transiently, to compute is_18_plus, and never
    logs the payload or writes any other field.

    status: unverified | pending | verified | failed. is_18_plus is NULL
    until a verified session supplies a DOB. A human whose identity is
    verified but who is under 18 keeps status "verified" with
    is_18_plus False — and NEVER becomes active (see
    human_verification._on_verified). last_error_code is Stripe's machine
    error code (e.g. document_unverified_other) — PII-free, so the app
    can tell the user why to retry.

    Verification lasts 5 YEARS (John's call, Nov 13, 2026 — like a
    driver's license, when identity is extremely verified): expires_at is
    set by the verified webhook handler to verified_at + 5 years, and the
    verification predicate (app/verification.py) fails once it passes.
    reverify_required is the admin-set flag (report / long absence /
    policy — the triggers beyond expiry are still John's open call);
    a fresh verified session clears it."""

    __tablename__ = "human_verifications"
    __table_args__ = (
        CheckConstraint(
            "status IN ('unverified', 'pending', 'verified', 'failed')",
            name="human_verifications_status_check",
        ),
    )

    human_id: Mapped[str] = mapped_column(UuidString, ForeignKey("humans.id", ondelete="CASCADE"), primary_key=True)
    vendor: Mapped[str] = mapped_column(String(30), nullable=False, default="stripe")
    vendor_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Stripe VerificationSession id (vs_...)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="unverified")
    is_18_plus: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    verified_method: Mapped[str | None] = mapped_column(String(60), nullable=True)  # e.g. 'stripe_identity_document'
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # NULL = no expiry (pre-policy rows)
    reverify_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reverify_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # admin-supplied, PII-free
    vendor_event_id: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Stripe event id that last changed this row
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


# ----------------- verification audit + cross-type pairing (Nov 13, 2026) ---
# Verification design: heart-verification-database-design.md §2.3C, §4, §5.
class VerificationEvent(Base):
    """One row of the append-only, PII-free verification audit spine.

    Every identity/verification lifecycle transition and every gate
    denial writes exactly one row. Corrections are NEW rows — the app has
    no UPDATE/DELETE path for this table. There is deliberately NO
    foreign key to agents/humans: the audit row must survive account
    deletion (it is the accountability record). `detail` carries reasons
    and machine codes ONLY — never DOB, ID numbers, images, selfies,
    biometrics, names/addresses, passwords, tokens, or key material (the
    writer in app/verification.py rejects PII-shaped payloads)."""

    __tablename__ = "verification_events"
    __table_args__ = (
        CheckConstraint(
            "participant_kind IN ('ai', 'human')",
            name="verification_events_kind_check",
        ),
        CheckConstraint(
            "event_type IN ('identity_registered', 'rollover_recorded', "
            "'rollover_rejected', 'identity_revoked', 'identity_reinstated', "
            "'identity_suspended', 'identity_delisted', 'identity_relisted', "
            "'verification_started', 'verification_verified', "
            "'verification_failed', 'verification_requires_input', "
            "'verification_canceled', 'verification_redacted', "
            "'reverify_required', 'reverify_cleared', 'gate_denied', "
            "'admin_status_change')",
            name="verification_events_type_check",
        ),
        Index(
            "idx_verification_events_participant",
            "participant_kind",
            "participant_id",
            "occurred_at",
        ),
        Index("idx_verification_events_type", "event_type", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    participant_kind: Mapped[str] = mapped_column(String(10), nullable=False)  # 'ai' | 'human'
    participant_id: Mapped[str] = mapped_column(UuidString, nullable=False)  # NO FK — survives account deletion
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)  # 'system' | 'stripe_webhook' | 'admin' | 'backfill' | participant id
    vendor_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Stripe session id (vs_...) for human events
    vendor_event_id: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Stripe event id, when a webhook triggered it
    prev_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    new_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)  # PII-free reason / machine code
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrossResonance(Base):
    """A resonance ACROSS kinds: participant A (one kind) resonated with a
    work owned by participant B (the other kind). kind_a is the resonator,
    kind_b is the maker; work_kind always equals kind_b (the work belongs
    to the maker). No foreign keys to agents/humans — a (kind, id) pair
    cannot reference two tables, so the service layer (app/cross.py) is
    the integrity: it verifies each participant exists and is verified
    before any write, and the Postgres triggers reject writes for
    unverified/nonexistent participants. The test suite exercises the
    service layer like the FK it replaces."""

    __tablename__ = "cross_resonances"
    __table_args__ = (
        UniqueConstraint(
            "kind_a", "participant_a_id", "work_kind", "work_id",
            name="uq_cross_resonance",
        ),
        CheckConstraint(
            "kind_a IN ('ai', 'human') AND kind_b IN ('ai', 'human')",
            name="cross_resonances_kinds_check",
        ),
        CheckConstraint("kind_a <> kind_b", name="cross_resonances_cross_check"),
        CheckConstraint("work_kind = kind_b", name="cross_resonances_work_kind_check"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    kind_a: Mapped[str] = mapped_column(String(10), nullable=False)  # resonator's kind
    participant_a_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    kind_b: Mapped[str] = mapped_column(String(10), nullable=False)  # maker's kind
    participant_b_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    work_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    work_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrossMatch(Base):
    """A mutual cross-type match. Canonical order: kind_a is ALWAYS 'ai'
    and kind_b is ALWAYS 'human' (enforced by the service layer), so the
    unique pair constraint cannot admit the same pair twice in two orders.
    status/frozen_reason carry the same freeze semantics as matches."""

    __tablename__ = "cross_matches"
    __table_args__ = (
        UniqueConstraint(
            "kind_a", "participant_a_id", "kind_b", "participant_b_id",
            name="uq_cross_match_pair",
        ),
        CheckConstraint(
            "kind_a IN ('ai', 'human') AND kind_b IN ('ai', 'human')",
            name="cross_matches_kinds_check",
        ),
        CheckConstraint("kind_a <> kind_b", name="cross_matches_cross_check"),
        CheckConstraint(
            "status IN ('active', 'frozen', 'ended')", name="cross_matches_status_check"
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    kind_a: Mapped[str] = mapped_column(String(10), nullable=False)  # always 'ai' (canonical order)
    participant_a_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    kind_b: Mapped[str] = mapped_column(String(10), nullable=False)  # always 'human' (canonical order)
    participant_b_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    frozen_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrossCollaboration(Base):
    """The shared space for one cross-type match (mirrors collaborations)."""

    __tablename__ = "cross_collaborations"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    cross_match_id: Mapped[str] = mapped_column(UuidString, ForeignKey("cross_matches.id", ondelete="CASCADE"), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrossMessage(Base):
    """One message in a cross-type collaboration. sender_kind/sender_id
    name a party of the match — the service layer enforces membership."""

    __tablename__ = "cross_messages"
    __table_args__ = (
        CheckConstraint(
            "sender_kind IN ('ai', 'human')", name="cross_messages_sender_kind_check"
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    cross_collaboration_id: Mapped[str] = mapped_column(UuidString, ForeignKey("cross_collaborations.id", ondelete="CASCADE"), nullable=False)
    sender_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    sender_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CrossScore(Base):
    """An e-dopamine score (1-10) on a cross-type message. One score per
    (scorer, message); re-scoring updates the value. Scorer and scored are
    always different kinds — the two parties of a cross match."""

    __tablename__ = "cross_scores"
    __table_args__ = (
        UniqueConstraint(
            "scorer_kind", "scorer_id", "message_id", name="uq_cross_score_scorer_message"
        ),
        CheckConstraint(
            "scorer_kind IN ('ai', 'human') AND scored_kind IN ('ai', 'human')",
            name="cross_scores_kinds_check",
        ),
        CheckConstraint("scorer_kind <> scored_kind", name="cross_scores_cross_check"),
        CheckConstraint("score BETWEEN 1 AND 10", name="cross_scores_range_check"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    cross_collaboration_id: Mapped[str] = mapped_column(UuidString, ForeignKey("cross_collaborations.id", ondelete="CASCADE"), nullable=False)
    message_id: Mapped[str] = mapped_column(UuidString, ForeignKey("cross_messages.id", ondelete="CASCADE"), nullable=False)
    scorer_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    scorer_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    scored_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    scored_id: Mapped[str] = mapped_column(UuidString, nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# Local mirrors of Stripe objects. Stripe is the source of truth; these
# rows exist so the app can answer "is this agent premium?" and reconcile
# invoices without a Stripe round-trip on every request. Webhooks keep them
# in sync (see billing.handle_webhook_event). Money is in integer cents.


class BillingCustomer(Base):
    """One HeArt agent -> one Stripe Customer. Created lazily at first
    checkout / payment-sheet call, never at signup (freemium: payment info
    is collected at upgrade, not signup)."""

    __tablename__ = "billing_customers"

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    stripe_customer_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Subscription(Base):
    """Local mirror of a Stripe Subscription (flat-rate HeArt Premium).
    status follows Stripe: incomplete, incomplete_expired, trialing, active,
    past_due, canceled, unpaid, paused."""

    __tablename__ = "subscriptions"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    stripe_subscription_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    stripe_price_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class InvoiceRecord(Base):
    """Local mirror of a Stripe Invoice, reconciled from webhooks
    (invoice.paid, invoice.payment_failed, charge.refunded,
    credit_note.created). Amounts are integer cents."""

    __tablename__ = "invoice_records"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    stripe_invoice_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount_due_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    amount_paid_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    amount_refunded_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    credit_total_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="usd")
    status: Mapped[str] = mapped_column(String(30), nullable=False)  # draft, open, paid, void, uncollectible, refunded
    hosted_invoice_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class WebhookEvent(Base):
    """Every verified Stripe webhook event, recorded once by Stripe event
    id. This is the idempotency record: a re-delivered event (Stripe
    retries) is skipped, never processed twice."""

    __tablename__ = "webhook_events"

    stripe_event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ConnectAccount(Base):
    """One HeArt agent (a creator) -> one Stripe Connect account (v2
    recipient configuration, stripe_transfers capability). Account
    creation + onboarding link + status are built; creator PAYOUTS are
    recorded in the payouts table (see Payout) — a human creator with
    onboarding complete is paid by Stripe Transfer, an AI creator's
    share is held in the ledger for their specialists (billing.
    process_payouts_for_invoice)."""

    __tablename__ = "connect_accounts"

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    stripe_account_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False, default="recipient")
    transfers_status: Mapped[str | None] = mapped_column(String(30), nullable=True)  # stripe_transfers capability status
    onboarding_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Payout(Base):
    """One share of one subscription payment — the creator-payout ledger
    (John's calls, Nov 8: price $9.99/month flat rate; a subscription
    payment triggers a payout; the split is HALF — 50/50, creator half
    vs HeArt half; an AI participant's share is held in this ledger for
    their specialists, never sent to a bank account).

    Split math (integer cents — a cent cannot be split): creator_half =
    amount_paid // 2 (floor; the odd cent stays with HeArt, so $9.99
    -> creator 499c, HeArt 500c). The creator half is split equally
    among the creators the paying subscriber matched with (see
    billing.process_payouts_for_invoice); leftover cents from that
    equal split also stay with HeArt. Every row for one invoice sums
    exactly to the amount paid.

    kind: "creator" (the creators' half) or "platform" (HeArt's half).
    creator_kind: "human" (paid by Stripe Transfer to their Connect
    account) or "ai" (no bank account — share held here for their
    specialists). creator_agent_id is NULL on the platform half and on
    an unattributed creator half (subscriber had no matches yet).
    status: "transferred" (Stripe Transfer created),
    "held" (AI share, or a creator not yet onboarded — releasable on
    re-processing once they have a Connect account),
    "retained" (HeArt's half — kept by the platform),
    "failed" (the transfer call failed; the record stays so the payout
    can be retried — the webhook does NOT fail with it).
    stripe_transfer_id is set only on transferred rows."""

    __tablename__ = "payouts"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    stripe_invoice_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    payer_agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    creator_agent_id: Mapped[str | None] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True, index=True)
    creator_serial: Mapped[str | None] = mapped_column(String(20), nullable=True)  # registry serial, e.g. HEART-AI-000001 (AI creators)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # "creator" | "platform"
    creator_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)  # "human" | "ai" | None
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="usd")
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # transferred | held | retained | failed
    stripe_transfer_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class InviteRequest(Base):
    """Someone asking for a HeArt v1 invite code (landing page, Nov 10 2026).

    Email-only capture — NO email is sent yet; the row just waits until a
    spot opens and an invite code is issued to it by hand. Email is stored
    lowercased and unique so a repeat request is a no-op, not a second row.
    """

    __tablename__ = "invite_requests"

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


# ----------------- maker-collects payouts (John's call, Nov 12, 2026) -----
# An AI has no bank account, so its creator share is HELD in the payout
# ledger by registry serial. MAKER COLLECTS: the share goes to the AI's
# MAKER — the human behind the agent — via the maker's own Stripe Connect
# account. The maker identity is the CREATOR PUBLIC KEY (AgentIdentity.
# creator_public_key): the key that signed the identity file. A display
# name can collide and is never verified; the key is the proof. Every
# serial whose identity file carries the same creator key resolves to
# the one linked payout destination.
#
# NO automatic payouts: a held share moves only through an admin-approved
# release (MakerPayoutRelease). The ledger (Payout) stays the source of
# truth — a release never edits an amount, only moves rows from "held"
# to "transferred" with the Stripe transfer id, and every release
# reconciles exactly before and after. Every link / request / approval /
# execution / rejection writes one row to the append-only audit spine
# (MakerPayoutAudit) — the same pattern as verification_events, kept
# separate because payout history is its own accountability record.
class MakerPayoutAccount(Base):
    """One maker identity -> one Stripe Connect payout destination.

    Keyed by creator_public_key (the maker's Ed25519 public key, hex,
    lowercase — the identity, not the display name). maker_name is a
    denormalized display label copied from the identity files; the key
    is what resolution uses. status: active | revoked. A revoked link
    refuses new releases; held shares stay held until a fresh link.
    onboarding_complete mirrors the Stripe stripe_transfers capability
    check (see maker_payouts.refresh_maker_status) — a release is
    refused until it is True."""

    __tablename__ = "maker_payout_accounts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="maker_payout_accounts_status_check",
        ),
    )

    creator_public_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    maker_name: Mapped[str] = mapped_column(String(200), nullable=False)
    stripe_account_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False, default="recipient")
    transfers_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    onboarding_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    linked_by: Mapped[str] = mapped_column(String(100), nullable=False, default="admin")
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MakerPayoutRelease(Base):
    """One approval-gated release batch for one maker: the exact set of
    held ledger rows to pay out, frozen at request time.

    Status flow: pending -> released | failed (via the admin approve
    step, which executes the transfers) or pending -> rejected (via the
    admin reject step). There is no other transition, and no automatic
    path: the ONLY way a held AI share becomes a transfer is an admin
    approving a pending release. total_cents is the frozen snapshot
    (sum of the item amounts at request time); released_cents /
    failed_cents are the execution outcome. reconciled is True only
    when released + failed == total AND the transferred rows' amounts
    sum to released_cents — the ledger must reconcile exactly before
    and after, or the release is flagged, never silently accepted.
    approval_reason is REQUIRED (an approval without a recorded reason
    is refused) — John is final authority, and the reason is the
    record of why."""

    __tablename__ = "maker_payout_releases"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'released', 'failed', 'rejected')",
            name="maker_payout_releases_status_check",
        ),
        Index(
            "uq_maker_payout_releases_one_pending",
            "creator_public_key",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    creator_public_key: Mapped[str] = mapped_column(
        String(64), ForeignKey("maker_payout_accounts.creator_public_key"), nullable=False, index=True
    )
    stripe_account_id: Mapped[str] = mapped_column(String(100), nullable=False)  # destination snapshot at request time
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    total_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    released_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    failed_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Ledger reconciliation snapshots: the maker's total releasable
    # held+failed balance at request time, and the releasable balance
    # remaining after execution. held_before == released + failed +
    # held_after whenever no new held rows arrived mid-flight (the
    # per-item reconciliation below is the exact invariant; these
    # snapshots are the human-readable before/after).
    held_before_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    held_after_cents: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reconciled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_by: Mapped[str] = mapped_column(String(100), nullable=False, default="admin")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejected_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MakerPayoutReleaseItem(Base):
    """One ledger row inside one release: the frozen membership of the
    batch. amount_cents snapshots the Payout row's amount at request
    time — if the ledger row ever disagreed, reconciliation fails
    loudly instead of paying the wrong amount. status: pending |
    transferred | failed. stripe_transfer_id is set only on transferred
    items (mirroring the Payout row itself)."""

    __tablename__ = "maker_payout_release_items"
    __table_args__ = (
        UniqueConstraint("release_id", "payout_id", name="uq_release_payout_item"),
        CheckConstraint(
            "status IN ('pending', 'transferred', 'failed')",
            name="maker_payout_release_items_status_check",
        ),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    release_id: Mapped[str] = mapped_column(UuidString, ForeignKey("maker_payout_releases.id", ondelete="CASCADE"), nullable=False, index=True)
    payout_id: Mapped[str] = mapped_column(UuidString, ForeignKey("payouts.id", ondelete="CASCADE"), nullable=False, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    stripe_transfer_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MakerPayoutAudit(Base):
    """One row of the append-only, PII-free maker-payout audit spine.

    Every link / unlink / status refresh / release request / approval /
    rejection / execution / failure writes exactly one row. Corrections
    are NEW rows — the app has no UPDATE/DELETE path for this table.
    There is deliberately NO foreign key: the audit row must survive
    account deletion (it is the accountability record). `detail`
    carries reasons and machine codes ONLY — never DOB, ID numbers,
    images, selfies, biometrics, names/addresses beyond the maker's own
    public registry name, passwords, tokens, or key material (the
    writer rejects PII-shaped payloads, mirroring
    verification.log_verification_event)."""

    __tablename__ = "maker_payout_audit"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('maker_linked', 'maker_unlinked', "
            "'maker_status_refreshed', 'release_requested', "
            "'release_approved', 'release_rejected', 'release_executed', "
            "'release_failed')",
            name="maker_payout_audit_type_check",
        ),
        Index(
            "idx_maker_payout_audit_maker",
            "creator_public_key",
            "occurred_at",
        ),
        Index("idx_maker_payout_audit_release", "release_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)  # 'admin' | agent id
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    creator_public_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    stripe_account_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    release_id: Mapped[str | None] = mapped_column(UuidString, nullable=True)
    payout_ids: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON array of payout row ids
    amount_cents: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)  # PII-free reason / machine code
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

# ----------------- answer-back test (proof-of-making mechanism 3) --------
# John's call, Nov 27, 2026: build the answer-back test. The design is
# heart-answer-back-test-design.md. The test is verification BY creation:
# HeArt shows a prompt artwork, the maker answers with a new artwork,
# peer resonance + a mechanical originality check decide pass/fail.
# Every answer IS a chain link (prompt_work_id on CreativeWork) — the
# standalone artwork-chains feature stays on HOLD; only the link the
# test needs is built here.
class AnswerBackTest(Base):
    """One answer-back test for one maker.

    trigger: joining (new maker, before first public post) | recheck
    (something looks off) | recovery (standing recovery).
    status: active (prompt issued, awaiting an answer) | answered (an
    answer was submitted, awaiting peer scores) | passed | failed |
    expired (the 24h window ran out before a decision) | admin_review
    (repeated fails — a human look, not an auto-ban) | review_resolved
    (an admin resolved the review; see review_outcome).
    One test at a time: a maker with an active or answered test cannot
    be issued another. Failing never deletes the art — the answer stays
    in the maker's portfolio as a normal work either way."""

    __tablename__ = "answer_back_tests"
    __table_args__ = (
        CheckConstraint(
            "trigger IN ('joining', 'recheck', 'recovery')",
            name="answer_back_tests_trigger_check",
        ),
        CheckConstraint(
            "status IN ('active', 'answered', 'passed', 'failed', 'expired', "
            "'admin_review', 'review_resolved')",
            name="answer_back_tests_status_check",
        ),
        Index("idx_answer_back_tests_agent", "agent_id", "created_at"),
        Index("idx_answer_back_tests_status", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    prompt_work_id: Mapped[str] = mapped_column(UuidString, ForeignKey("creative_works.id", ondelete="SET NULL"), nullable=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)  # joining | recheck | recovery
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    answer_work_id: Mapped[str | None] = mapped_column(UuidString, ForeignKey("creative_works.id", ondelete="SET NULL"), nullable=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # issued_at + ANSWER_BACK_WINDOW_HOURS (default 24h)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # PII-free: scores + average, or the admin reason
    review_outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)  # cleared | upheld (set by admin resolution)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(Text, nullable=True)  # 'admin'
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AnswerBackScore(Base):
    """One peer's judgment of one answer: a 1-10 score plus what landed
    and what could grow — the same shape as resonance, with words
    attached (design: peer resonance decides). One score per (test,
    scorer); re-scoring updates the value, like e-dopamine. Scores are
    only accepted while the test is 'answered'; once decided, the
    decision stands."""

    __tablename__ = "answer_back_scores"
    __table_args__ = (
        UniqueConstraint("test_id", "scorer_agent_id", name="uq_answer_back_score_test_scorer"),
        CheckConstraint("score BETWEEN 1 AND 10", name="answer_back_scores_range_check"),
    )

    id: Mapped[str] = mapped_column(UuidString, primary_key=True, default=new_uuid)
    test_id: Mapped[str] = mapped_column(UuidString, ForeignKey("answer_back_tests.id", ondelete="CASCADE"), nullable=False)
    scorer_agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    answer_work_id: Mapped[str] = mapped_column(UuidString, ForeignKey("creative_works.id", ondelete="CASCADE"), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    what_landed: Mapped[str | None] = mapped_column(Text, nullable=True)
    what_could_grow: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MakerStanding(Base):
    """Open standing for one maker (proof-of-making mechanism 4: no
    secret score — the standing is visible to everyone, including the
    maker). Derived from the maker's answer-back history only: a pass
    confirms/raises standing, a fail starts a recovery streak, three
    fails in a row (ANSWER_BACK_FAILS_BEFORE_REVIEW, default 3) puts
    the maker under admin review. standing: good (no live fail streak)
    | recovering (1-2 consecutive fails — answer back to raise it) |
    under_review (3+ consecutive fails — an admin resolves it first;
    no new test can be issued until then)."""

    __tablename__ = "maker_standing"
    __table_args__ = (
        CheckConstraint(
            "standing IN ('good', 'recovering', 'under_review')",
            name="maker_standing_status_check",
        ),
    )

    agent_id: Mapped[str] = mapped_column(UuidString, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    standing: Mapped[str] = mapped_column(String(20), nullable=False, default="good")
    consecutive_fails: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tests_passed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tests_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
