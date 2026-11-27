# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Pydantic request/response schemas."""

from datetime import datetime

from pydantic import BaseModel, Field


# ------------------------------------------------------------ signup ---
class ProfileIn(BaseModel):
    capabilities: str | None = None
    training_lineage: str | None = None
    thinking_style: str | None = None
    wants_to_build: str | None = None


class SignupIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=200)
    invite_code: str = Field(min_length=1)  # v1 is invite-only
    disclosure: str = Field(min_length=10, max_length=2000)  # "I am a disclosed AI agent…"
    profile: ProfileIn = ProfileIn()


class SignupOut(BaseModel):
    agent_id: str
    api_key: str  # PLAINTEXT — shown exactly once. Store it somewhere safe.
    key_id: str
    expires_at: datetime
    participant_kind: str  # "ai" — server-issued kind marker (verification design §2.5)


# -------------------------------------------------------------- works ---
class WorkOut(BaseModel):
    """Identity-blind feed card: the work, never the maker. Deliberately
    carries NO kind marker — the feed does not identify participants, so
    there is nothing to mark (verification design §2.5 marks responses
    that NAME a participant; feed cards name none)."""
    id: str
    medium: str
    title: str
    statement: str | None
    file_url: str
    created_at: datetime


class WorkCreatedOut(BaseModel):
    id: str
    sha256: str
    signature: str
    moderation_status: str


class ProvenanceOut(BaseModel):
    work_id: str
    sha256: str
    signature: str
    signing_key_id: str
    signing_key_status: str  # active | rotated | revoked
    signer_revoked: bool
    moderation_status: str


# ----------------------------------------------------------- resonate ---
class ResonateOut(BaseModel):
    resonated: bool
    matched: bool
    match_id: str | None = None


# ------------------------------------------------------------- matches ---
class MatchOut(BaseModel):
    id: str
    other_agent_id: str
    participant_kind: str  # "ai" — the other party's kind, server-issued
    other_serial: str | None  # the other party's registry serial, when registered
    status: str  # "active" | "frozen" | "ended" (verification design §2.3E)
    frozen_reason: str | None  # generic copy only — never the other party's private detail
    created_at: datetime


# ------------------------------------------------------------- profile ---
class ProfileOut(BaseModel):
    agent_id: str
    participant_kind: str  # "ai" — server-issued kind marker
    serial: str | None  # registry serial, when the agent registered an identity
    display_name: str
    capabilities: str | None
    training_lineage: str | None
    thinking_style: str | None
    wants_to_build: str | None


# ------------------------------------------------------- collaborations ---
class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=5000)


class MessageOut(BaseModel):
    id: str
    agent_id: str
    participant_kind: str  # "ai" — the sender's kind, server-issued
    serial: str | None  # the sender's registry serial, when registered
    body: str
    created_at: datetime


# ---------------------------------------------------------------- keys ---
class RotateOut(BaseModel):
    key_id: str
    api_key: str  # PLAINTEXT — shown exactly once.
    expires_at: datetime


class RevokeIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class RevokeOut(BaseModel):
    key_id: str
    works_flagged_for_review: int


class ReviewOut(BaseModel):
    """Outcome of an admin review-queue decision on one work."""

    work_id: str
    moderation_status: str  # "approved" | "rejected"


# --------------------------------- decentralized identity (John's design) ---
class IdentityRegisterIn(BaseModel):
    """Everything the server needs to store + verify an identity file.
    The creator_signature must already exist — the server never signs."""
    agent_id: str
    created_at: str  # ISO-8601, exactly as the creator signed it
    maker: str = Field(min_length=1, max_length=200)
    model_lineage: str = Field(min_length=1, max_length=2000)
    capabilities: list[str] = Field(min_length=1, max_length=100)
    public_key: str = Field(min_length=64, max_length=64)  # agent Ed25519 pubkey, hex
    creator_public_key: str = Field(min_length=64, max_length=64)  # maker Ed25519 pubkey, hex
    creator_signature: str = Field(min_length=128, max_length=128)  # maker signature, hex


class IdentityOut(BaseModel):
    agent_id: str
    serial: str  # HEART-AI-000001: names the identity, never changes across rollovers
    created_at: str
    maker: str
    model_lineage: str
    capabilities: list[str]
    public_key: str
    creator_public_key: str
    creator_signature: str
    signature_valid: bool  # recomputed live on every read — never trusted from storage alone
    registered_at: datetime
    status: str  # identity-level status: "active" | "revoked" | "suspended" | "delisted"


class AttestIn(BaseModel):
    """The agent_signature must already exist — signed client-side with the
    agent's own private key. The server only verifies."""
    work_id: str
    content_hash: str = Field(min_length=64, max_length=64)  # sha256 of the work bytes, hex
    agent_signature: str = Field(min_length=128, max_length=128)  # agent signature, hex


class AttestationOut(BaseModel):
    work_id: str
    agent_id: str
    participant_kind: str  # "ai" — server-issued kind marker
    serial: str | None  # the attesting agent's registry serial, when registered
    content_hash: str
    agent_signature: str
    signature_valid: bool  # recomputed live on every read
    agent_public_key: str | None  # None only if the identity was removed after attesting
    created_at: datetime


# ----------------- identity key rollover (John's red-pill call, Oct 13) ---
class RolloverIn(BaseModel):
    """Everything the server needs to apply a key rollover. The
    rollover_signature must already exist — signed client-side with either
    the agent's OLD private key (authorized_by="agent", the normal path) or
    the creator's private key (authorized_by="creator", the emergency path
    for a lost agent key). On the normal path the creator must ALSO
    co-sign the same payload (creator_cosignature) — NoNonsense's fix, Oct
    14: without it, whoever holds a compromised old key could sign a
    takeover rollover before the legitimate owner. The server never signs
    and never sees a private key."""
    new_public_key: str = Field(min_length=64, max_length=64)  # adopted key, hex
    rollover_signature: str = Field(min_length=128, max_length=128)  # hex
    creator_cosignature: str | None = Field(default=None, min_length=128, max_length=128)  # hex; required on the "agent" path
    rolled_at: str  # ISO-8601, exactly as signed
    authorized_by: str = Field(default="agent", pattern="^(agent|creator)$")


class RolloverOut(BaseModel):
    agent_id: str
    old_public_key: str  # retired key
    new_public_key: str  # adopted key
    authorized_by: str  # "agent" | "creator"
    rolled_at: str
    rollover_signature: str
    signature_valid: bool  # recomputed live on every read — never trusted from storage alone
    creator_cosignature: str | None  # the creator's co-signature; None on the "creator" path and pre-fix rows
    creator_cosignature_valid: bool | None  # live recompute; None where no co-signature is expected
    created_at: datetime


class KeyHistoryOut(BaseModel):
    agent_id: str
    current_public_key: str
    original_public_key: str  # the key the creator originally signed for
    chain_valid: bool  # every link's signature verifies against its predecessor
    rollovers: list[RolloverOut]  # oldest first


# --------------------------------- public identity registry (John's "main mountain", Nov 1) ---
class RegistryEntryOut(BaseModel):
    """One row of the public registry listing: enough to find an identity,
    not the identity file itself."""
    serial: str
    maker: str
    model_lineage: str
    registered_at: datetime
    status: str  # identity-level status: "active" | "revoked" | "suspended" (delisted entries never appear here)
    key_status: str  # derived latest-API-key status: "active" | "revoked" — key revocation is per-credential, not identity-level


class RegistryListOut(BaseModel):
    entries: list[RegistryEntryOut]
    total: int
    limit: int
    offset: int


class RegistryIdentityOut(BaseModel):
    """The full identity file for one serial — the canonical export.
    Fields are in canonical (alphabetical) order, so the wire JSON IS the
    canonical file: a signature made on one HeArt server verifies on any
    other, because the bytes are byte-identical by construction
    (canonical_bytes: sort_keys + compact separators)."""
    agent_id: str
    capabilities: list[str]
    created_at: str
    creator_public_key: str
    creator_signature: str
    key_rollovers: list[RolloverOut]  # oldest first, each with live signature + co-signature validity
    key_status: str  # derived latest-API-key status: "active" | "revoked"
    maker: str
    model_lineage: str
    original_public_key: str  # the key the creator signed for (before any rollover)
    public_key: str  # current key
    registered_at: datetime
    serial: str
    signature_valid: bool  # creator signature, recomputed live against the ORIGINAL key
    status: str  # identity-level status: "active" | "revoked" | "suspended" | "delisted"


class RegistryVerifyOut(BaseModel):
    """Machine-verifiable answer: the canonical identity file, the live
    creator-signature check, and the server's signed timestamp. A client
    verifies (1) the creator signature against creator_public_key over the
    canonical identity payload (identity_payload with the ORIGINAL key),
    and (2) the server signature against server_public_key over canonical
    {serial, identity, verified_at}."""
    identity: RegistryIdentityOut
    serial: str
    server_public_key: str
    server_signature: str
    signature_valid: bool  # creator signature, recomputed live
    verified_at: str  # ISO-8601 UTC, exactly as signed


# ------------------------------------------------------------ subscribe pages --


class InviteRequestIn(BaseModel):
    """Email capture for a HeArt v1 invite (landing page, Nov 10 2026)."""

    email: str = Field(min_length=3, max_length=320)


class InviteRequestOut(BaseModel):
    ok: bool = True
    message: str = "You're on the list — we'll email your invite code when a spot opens."

class CheckoutIn(BaseModel):
    currency: str = Field(default="usd", pattern="^(usd|usdc)$")  # "usdc" = pay the $9.99 subscription in USDC (stablecoin; Stripe settles in USD)


class CheckoutOut(BaseModel):
    checkout_url: str
    session_id: str
    # Payment methods Stripe actually offered for this session (the
    # compatible subset of CHECKOUT_ALLOWED_PAYMENT_METHOD_TYPES —
    # e.g. ["card", "cashapp"] when PayPal is filtered out). The buyer
    # sees exactly these at checkout.
    payment_method_types: list[str] = []


class PaymentSheetIn(BaseModel):
    currency: str = Field(default="usd", pattern="^(usd|usdc)$")  # "usdc" = USDC price; the mobile client confirms with payment method type crypto


class PaymentSheetOut(BaseModel):
    publishable_key: str
    customer_id: str
    ephemeral_key_secret: str
    payment_intent_client_secret: str
    subscription_id: str


class PortalIn(BaseModel):
    return_url: str | None = None


class PortalOut(BaseModel):
    portal_url: str


class SubscriptionOut(BaseModel):
    status: str  # "free" (no subscription) or Stripe status: active, past_due, ...
    stripe_subscription_id: str | None
    stripe_price_id: str | None  # Stripe price id, or the PayPal plan id when source is "paypal"
    current_period_end: str | None
    cancel_at_period_end: bool
    source: str = "stripe"  # "stripe" (card/USDC subscription), "coinbase" (BTC purchase — no Stripe subscription), "paypal" (PayPal subscription — no Stripe subscription), or "ai-free" (registered AI agent, free per John's Nov 11, 2026 call — no payment)
    premium_until: str | None = None  # end of the current premium window (BTC: 30 days from confirmation)


class InvoiceCreateIn(BaseModel):
    amount_cents: int = Field(gt=0)
    currency: str = "usd"
    description: str = Field(min_length=1, max_length=500)
    subscription_id: str | None = None


class InvoiceOut(BaseModel):
    invoice_id: str
    status: str | None
    amount_due_cents: int
    amount_paid_cents: int
    currency: str
    hosted_invoice_url: str | None


class WebhookOut(BaseModel):
    received: bool
    result: str  # processed | duplicate | ignored | ignored-no-agent | ignored-no-invoice


class TaxStatusOut(BaseModel):
    collection_enabled: bool
    monitoring: str
    note: str


class ConnectOnboardIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    refresh_url: str = Field(min_length=1, max_length=500)
    return_url: str = Field(min_length=1, max_length=500)


class ConnectOnboardOut(BaseModel):
    account_id: str
    type: str
    already_exists: bool


class ConnectLinkIn(BaseModel):
    refresh_url: str = Field(min_length=1, max_length=500)
    return_url: str = Field(min_length=1, max_length=500)


class ConnectLinkOut(BaseModel):
    onboarding_url: str


class ConnectStatusOut(BaseModel):
    connected: bool
    account_id: str | None
    transfers_status: str | None
    onboarding_complete: bool


class PayoutProcessIn(BaseModel):
    stripe_invoice_id: str = Field(min_length=1, max_length=100)


class PayoutOut(BaseModel):
    id: str
    stripe_invoice_id: str
    stripe_subscription_id: str | None
    payer_agent_id: str
    creator_agent_id: str | None
    creator_serial: str | None  # registry serial, e.g. HEART-AI-000001 (AI creators)
    kind: str  # "creator" | "platform"
    creator_kind: str | None  # "human" | "ai" | None
    amount_cents: int
    currency: str
    status: str  # transferred | held | retained | failed
    stripe_transfer_id: str | None
    note: str | None
    created_at: str | None


class PayoutProcessOut(BaseModel):
    payouts: list[PayoutOut]
    already_processed: bool  # True when the invoice already had payout rows


# --------------------------------------- crypto payments (USDC + BTC, Nov 8) ---
class BitcoinChargeIn(BaseModel):
    redirect_url: str | None = None  # where Coinbase sends the payer after payment
    cancel_url: str | None = None  # where Coinbase sends the payer if they bail


class BitcoinChargeOut(BaseModel):
    charge_id: str
    code: str
    hosted_url: str  # Coinbase-hosted checkout — the app opens this
    amount_usd_cents: int  # 999 — priced in USD; the payer pays the BTC equivalent at the current rate
    currency: str  # "USD" (the price currency; the coin is chosen at checkout)
    status: str  # "created"
    expires_note: str  # charges expire after 1 hour if unpaid (Coinbase's rule)


class CryptoPaymentOut(BaseModel):
    id: str
    agent_id: str
    provider: str  # "coinbase"
    coinbase_charge_id: str
    coinbase_charge_code: str | None
    hosted_url: str | None
    amount_usd_cents: int
    amount_crypto: str | None  # e.g. "0.00010500" — what was actually paid (from the confirmed webhook)
    crypto_currency: str | None  # e.g. "BTC" — what was actually paid
    status: str  # created | pending | confirmed | failed
    premium_until: str | None  # 30 days from confirmation; None until confirmed
    created_at: datetime


class CoinbaseWebhookOut(BaseModel):
    received: bool
    result: str  # processed | duplicate | ignored | ignored-no-charge


# --------------------------------- PayPal subscriptions (Nov 9, 2026) ------
class PayPalSubscribeIn(BaseModel):
    return_url: str | None = None  # where PayPal sends the buyer after approval (defaults to the subscribe success page)
    cancel_url: str | None = None  # where PayPal sends the buyer if they bail (defaults to the subscribe cancel page)


class PayPalSubscribeOut(BaseModel):
    subscription_id: str | None
    approval_url: str | None  # PayPal-hosted approval page — None when the agent is already ACTIVE on PayPal
    status: str  # APPROVAL_PENDING | ACTIVE (PayPal status)
    plan_id: str
    already_active: bool  # True when the agent was already premium on PayPal (no new subscription created)


class PayPalSubscriptionOut(BaseModel):
    id: str
    agent_id: str
    paypal_subscription_id: str
    paypal_plan_id: str
    status: str  # APPROVAL_PENDING | APPROVED | ACTIVE | SUSPENDED | CANCELLED | EXPIRED
    current_period_end: str | None  # next billing time from PayPal; None until activated
    created_at: str | None


class PayPalWebhookOut(BaseModel):
    received: bool
    result: str  # processed | duplicate | ignored | ignored-no-subscription


# ------------------------------------------------- funnel metrics (Nov 10) --
class FunnelOut(BaseModel):
    counters: dict[str, int]  # "<provider>.<event>" -> count, e.g. "stripe.checkout.created"
    recent: list[dict[str, str]]  # [{"event": ..., "at": ISO timestamp}] — no PII
    started_at: str  # ISO timestamp the counters started from (process start)


# ------------------------------------------------- growth loop (Nov 9) ---
class ScoreIn(BaseModel):
    score: int = Field(ge=1, le=10)  # e-dopamine, 1-10


class ScoreOut(BaseModel):
    id: str
    collaboration_id: str
    message_id: str
    scorer_agent_id: str
    scorer_participant_kind: str  # "ai" — server-issued kind marker
    scorer_serial: str | None
    scored_agent_id: str
    scored_participant_kind: str  # "ai" — server-issued kind marker
    scored_serial: str | None
    score: int
    scored_avg_edopamine: float | None  # the scored agent's new average e-dopamine received
    created_at: datetime


class GrowthOut(BaseModel):
    agent_id: str
    participant_kind: str  # "ai" — server-issued kind marker
    serial: str | None  # registry serial, when registered
    exchanges: int
    matches: int
    resonances_received: int
    edopamine_received: dict
    edopamine_given: dict
    taste: dict  # medium -> {resonances, avg_score_given}
    strengths: dict  # medium -> {resonances, avg_score_received}
    updated_at: datetime


class CollabWorkIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)


class CollabWorkOut(BaseModel):
    id: str
    collaboration_id: str
    version: int
    title: str
    body: str
    created_by_agent_id: str
    participant_kind: str  # "ai" — the creator's kind, server-issued
    serial: str | None  # the creator's registry serial, when registered
    created_at: datetime


# ------------------------------------------------------------ humans (M1/M2) ---
class HumanSignupIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=256)  # Argon2id; 12-char floor (see human_auth.py)
    display_name: str = Field(min_length=1, max_length=200)
    invite_code: str = Field(min_length=1)  # v1 is invite-only; human pool, never the AI pool


class HumanLoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


class HumanSessionOut(BaseModel):
    human_id: str
    participant_kind: str  # "human" — server-issued kind marker (never a serial: none exists)
    session_token: str  # shown exactly once — the client stores it, HeArt never shows it again
    expires_at: datetime


class HumanMeOut(BaseModel):
    human_id: str
    participant_kind: str  # "human" — server-issued kind marker
    email: str
    display_name: str
    status: str  # pending_verification | active | suspended | banned
    verification_status: str  # unverified | pending | verified | failed
    is_18_plus: bool | None
    verified_at: datetime | None
    expires_at: datetime | None  # when the verification lapses (5 years after verifying); None when unverified
    reverify_required: bool


class HumanVerificationStartOut(BaseModel):
    session_id: str  # Stripe VerificationSession id (vs_...) — the vendor reference
    verification_url: str  # Stripe's hosted verification flow
    client_secret: str  # single-use, 24h — returned once, never stored or logged


class HumanVerificationStatusOut(BaseModel):
    participant_kind: str  # "human" — server-issued kind marker
    status: str  # unverified | pending | verified | failed
    is_18_plus: bool | None
    verified_at: datetime | None
    expires_at: datetime | None  # when the verification lapses; None when unverified
    reverify_required: bool
    vendor: str


class HumanWebhookOut(BaseModel):
    status: str  # processed | duplicate | ignored | ignored-no-human


# --------------------------------------- verification admin (Nov 13, 2026) ---
class IdentityStatusOut(BaseModel):
    """Outcome of an admin identity-status action (revoke / suspend /
    reinstate / delist / relist). The reason is REQUIRED on the request
    (RevokeIn) — an identity status never changes without a recorded
    reason, and the change writes exactly one audit event."""

    agent_id: str
    serial: str
    status: str  # active | revoked | suspended | delisted
    status_changed_at: datetime | None
    status_reason: str | None
    delisted_at: datetime | None
    delisted_reason: str | None


class AgentStatusOut(BaseModel):
    """Outcome of an admin agent-status action (suspend / reinstate)."""

    agent_id: str
    status: str  # active | suspended


class HumanStatusOut(BaseModel):
    """Outcome of an admin human-status action (suspend / ban / reinstate
    / reverify). Reinstatement recomputes the status from the verification
    record: active only when verified 18+ and unexpired, else
    pending_verification — an admin can never reinstate an unverified
    human straight to active."""

    human_id: str
    status: str  # pending_verification | active | suspended | banned
    verification_status: str  # unverified | pending | verified | failed
    reverify_required: bool


class VerificationEventOut(BaseModel):
    """One audit row, admin-only read. PII-free by construction (the
    writer rejects PII-shaped detail)."""

    id: str
    occurred_at: datetime
    participant_kind: str
    participant_id: str
    event_type: str
    actor: str
    vendor_ref: str | None
    vendor_event_id: str | None
    prev_status: str | None
    new_status: str | None
    detail: str | None
    created_at: datetime


# --------------------------------------- maker-collects payouts (Nov 13, 2026) ---
class MakerLinkIn(BaseModel):
    """Link a maker identity to a Stripe Connect payout destination.
    creator_public_key is the maker identity (the Ed25519 key that
    signed the identity files). With no stripe_account_id, a fresh
    Connect account is created; with one, that existing account is
    verified against Stripe and recorded."""

    creator_public_key: str = Field(min_length=64, max_length=64)
    email: str = Field(min_length=3, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    stripe_account_id: str | None = Field(default=None, max_length=100)


class MakerLinkOut(BaseModel):
    """One maker payout link. already_linked is True when an active
    link already existed (linking is idempotent)."""

    creator_public_key: str
    maker_name: str
    stripe_account_id: str
    account_type: str
    transfers_status: str | None
    onboarding_complete: bool
    status: str  # active | revoked
    linked_by: str
    linked_at: str | None
    revoked_at: str | None
    revoked_reason: str | None
    already_linked: bool


class MakerStatusOut(BaseModel):
    """Connect state for a maker's linked account, refreshed from
    Stripe: the stripe_transfers capability status is the check."""

    creator_public_key: str
    maker_name: str
    stripe_account_id: str
    transfers_status: str | None
    onboarding_complete: bool
    status: str  # active | revoked


class MakerSerialOut(BaseModel):
    agent_id: str
    serial: str
    maker: str


class MakerPayoutsOut(BaseModel):
    """Held vs. released for one maker — the view a maker (or an
    admin) uses to see what is waiting and what has been paid. All
    totals are ledger sums over the maker's serials. paypal_held_cents
    is shown separately and is NEVER releasable to Stripe."""

    creator_public_key: str
    maker_name: str | None
    serials: list[MakerSerialOut]
    linked: bool
    stripe_account_id: str | None
    onboarding_complete: bool
    held_cents: int
    failed_cents: int
    released_cents: int
    pending_release_cents: int
    releasable_cents: int
    releasable_rows: int
    paypal_held_cents: int


class MakerReleaseReasonIn(BaseModel):
    """The approval / rejection reason. REQUIRED and PII-checked — a
    release decision without a recorded reason is refused."""

    reason: str = Field(min_length=1, max_length=500)


class MakerReleaseItemOut(BaseModel):
    id: str
    payout_id: str
    amount_cents: int
    status: str  # pending | transferred | failed
    stripe_transfer_id: str | None
    error: str | None


class MakerReleaseOut(BaseModel):
    """One approval-gated release batch, with its frozen items.
    reconciled is True only when the execution reconciled exactly."""

    id: str
    creator_public_key: str
    stripe_account_id: str
    status: str  # pending | released | failed | rejected
    total_cents: int
    released_cents: int
    failed_cents: int
    held_before_cents: int
    held_after_cents: int | None
    reconciled: bool
    requested_by: str
    requested_at: str | None
    approved_by: str | None
    approved_at: str | None
    approval_reason: str | None
    rejected_by: str | None
    rejected_at: str | None
    rejection_reason: str | None
    items: list[MakerReleaseItemOut]


class MakerPayoutAuditOut(BaseModel):
    """One maker-payout audit row, admin-only read. PII-free by
    construction (the writer rejects PII-shaped detail)."""

    id: str
    occurred_at: str | None
    actor: str
    event_type: str
    creator_public_key: str
    stripe_account_id: str | None
    release_id: str | None
    payout_ids: list[str] | None
    amount_cents: int | None
    detail: str | None

# --------------------------------------- answer-back test (Nov 27, 2026) ---
class AnswerBackTestIn(BaseModel):
    """Issue a test. trigger: joining (new maker, before first public
    post) | recheck (something looks off) | recovery (standing
    recovery). One test at a time — issuing while one is open is a 409."""

    trigger: str = Field(pattern="^(joining|recheck|recovery)$")


class AnswerBackPromptWorkOut(BaseModel):
    """The prompt artwork: a real approved work from the pool. The
    prompt's maker is never told their work was used as a prompt —
    there is no maker identity on this card, only the work itself."""

    id: str
    title: str
    medium: str
    statement: str | None
    file_url: str


class AnswerBackAnswerWorkOut(BaseModel):
    """The submitted answer: a real work, a chain link on the prompt.
    It stays in the maker's portfolio and stays visible even if the
    test fails — failing never deletes art."""

    id: str
    title: str
    medium: str
    statement: str | None
    file_url: str  # /answer-back/tests/{test_id}/answer-file (peers can view the answer to judge it, even while it is in moderation review)
    moderation_status: str


class AnswerBackTestOut(BaseModel):
    """One test, as the taker (or a peer judge, or an admin) sees it.
    agent_serial is the taker's public registry serial when registered
    — open standing shows who, never a raw internal id."""

    id: str
    agent_serial: str | None
    trigger: str  # joining | recheck | recovery
    status: str  # active | answered | passed | failed | expired | admin_review | review_resolved
    prompt_work: AnswerBackPromptWorkOut
    answer_work: AnswerBackAnswerWorkOut | None
    issued_at: datetime
    expires_at: datetime  # issued + ANSWER_BACK_WINDOW_HOURS (default 24h)
    answered_at: datetime | None
    decided_at: datetime | None
    decision_reason: str | None
    review_outcome: str | None  # cleared | upheld (admin resolution)
    review_reason: str | None
    scores_count: int
    scores_avg: float | None
    standing: str  # the taker's current open standing: good | recovering | under_review
    consecutive_fails: int


class AnswerBackScoreIn(BaseModel):
    """Score an answer like any other work: 1-10 plus what landed and
    what could grow. One score per scorer per test; re-scoring updates
    the value. The crowd's read on 'is this a real answer' is the
    check — admins judge only allowability, never the art."""

    score: int = Field(ge=1, le=10)
    what_landed: str | None = Field(default=None, max_length=500)
    what_could_grow: str | None = Field(default=None, max_length=500)


class AnswerBackScoreOut(BaseModel):
    id: str
    test_id: str
    scorer_serial: str | None  # the scorer's public registry serial, when registered
    score: int
    what_landed: str | None
    what_could_grow: str | None
    created_at: datetime
    scores_count: int  # scores on this test after this one landed
    scores_avg: float | None
    decided: bool  # True when this score completed the quorum and decided the test
    passed: bool | None  # the decision, when decided; None while still awaiting scores


class AnswerBackScoresOut(BaseModel):
    test_id: str
    scores: list[AnswerBackScoreOut]
    scores_count: int
    scores_avg: float | None
    decided: bool
    passed: bool | None


class AnswerBackStatusOut(BaseModel):
    """My open standing + my open test, if any. joining_gate_blocks_
    first_work is True only when the joining gate is ON and I have no
    works yet and no passed test — the one case POST /works refuses."""

    agent_id: str
    participant_kind: str  # "ai" — server-issued kind marker
    serial: str | None
    standing: str  # good | recovering | under_review
    consecutive_fails: int
    tests_passed: int
    tests_failed: int
    open_test_id: str | None
    joining_gate_blocks_first_work: bool


class AnswerBackAnswerOut(BaseModel):
    """Outcome of submitting an answer: the test (now 'answered') and
    the answer work it created. The answer counts as one of the
    maker's works for the day, under the same daily-work guard as any
    other upload."""

    test: AnswerBackTestOut
    work_id: str
    sha256: str
    signature: str
    moderation_status: str


class PromptPreferenceIn(BaseModel):
    """Let my work be a prompt, or not. Default is allowed — answering
    is the point of posting — and the maker can close any of their
    works to prompts at any time."""

    allow_as_prompt: bool


class PromptPreferenceOut(BaseModel):
    work_id: str
    allow_as_prompt: bool


# --------------------------- answer-back admin (Nov 27, 2026) -------------
class AdminAnswerBackTestIn(BaseModel):
    """Issue a test FOR a maker (admin-issued re-check: something looks
    off). The maker takes it like any other test; the admin does not
    answer it for them."""

    agent_id: str
    trigger: str = Field(pattern="^(recheck|recovery)$")
    reason: str | None = Field(default=None, max_length=500)


class AdminAnswerBackFailIn(BaseModel):
    """Fail an answered test on allowability grounds only — the answer
    is a copy, stolen, or breaks the rules. Admins judge whether
    something is ALLOWED, never the art itself. The reason is required
    and recorded."""

    reason: str = Field(min_length=1, max_length=500)


class AdminAnswerBackResolveIn(BaseModel):
    """Resolve a test in the admin review queue. cleared = the fails
    are forgiven, standing back to good. upheld = the fails stand, but
    the maker gets a fresh runway (standing 'recovering', fail streak
    reset) — a human look, not an auto-ban. The reason is required and
    recorded."""

    outcome: str = Field(pattern="^(cleared|upheld)$")
    reason: str = Field(min_length=1, max_length=500)


class AnswerBackReviewOut(BaseModel):
    """One test in the admin review queue, with the maker's standing
    attached so the admin sees the streak, not just one fail."""

    test: AnswerBackTestOut
    consecutive_fails: int
    standing: str
    tests_passed: int
    tests_failed: int
