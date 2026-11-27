# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Maker-collects payouts (John's call, Nov 12, 2026).

An AI has no bank account, so its creator share is HELD in the payout
ledger by registry serial. MAKER COLLECTS: the share goes to the AI's
MAKER — the human behind the agent — via the maker's own Stripe Connect
account. The maker identity is the CREATOR PUBLIC KEY
(AgentIdentity.creator_public_key): the Ed25519 key that signed the
identity file. A display name can collide and is never verified; the
key is the proof. Every serial whose identity file carries the same
creator key resolves to the one linked payout destination.

Flow (no automatic payouts — every step below is an explicit act):
  1. LINK: an admin links a maker identity (creator key) to a Stripe
     Connect account — created here via the same v2 recipient
     configuration as creator onboarding, or an existing account id
     verified against Stripe. The maker completes onboarding in
     Stripe's hosted flow; HeArt never sees identity/bank details.
  2. REQUEST: an admin requests a release for the maker. The service
     freezes the exact set of releasable held rows (Stripe-rail AI
     shares for the maker's serials — PayPal-rail rows are NEVER
     releasable to Stripe, because that money is not in Stripe) into
     a pending release with a frozen total. Nothing moves.
  3. APPROVE: an admin approves the pending release WITH A REASON.
     The approval executes the Stripe Transfers to the maker's linked
     account, one per row, and reconciles exactly. This is the ONLY
     way a held AI share becomes a transfer: the invoice re-processing
     path (billing._retry_payout_rows) never touches AI rows, and a
     maker link does not change that.
  4. REJECT: an admin rejects a pending release with a reason. The
     rows stay held and can be requested again later.

The ledger (Payout) stays the source of truth: a release never edits
an amount, only moves rows from "held"/"failed" to "transferred" with
the Stripe transfer id. Every link / unlink / status refresh / request
/ approval / rejection / execution / failure writes exactly one row to
the append-only, PII-free audit spine (MakerPayoutAudit) — the same
pattern as verification_events, kept separate because payout history
is its own accountability record.

TRUST ANCHOR (honest limitation): linking is admin-mediated. The admin
(John / Muse, the top admins) verifies out-of-band that the person
onboarding the Connect account is the maker behind the creator key.
A cryptographic self-serve link — the maker proving key ownership by
signing a challenge with the creator private key — is the recommended
follow-up; it is NOT built here. The money control does not depend on
it: no transfer happens without a separate admin approval with a
recorded reason, whatever the link says.
"""

import json

from sqlalchemy.orm import Session

from . import billing, identity_crypto, verification
from .models import (
    AgentIdentity,
    MakerPayoutAccount,
    MakerPayoutAudit,
    MakerPayoutRelease,
    MakerPayoutReleaseItem,
    Payout,
    utcnow,
)

AUDIT_EVENT_TYPES = frozenset(
    {
        "maker_linked",
        "maker_unlinked",
        "maker_status_refreshed",
        "release_requested",
        "release_approved",
        "release_rejected",
        "release_executed",
        "release_failed",
    }
)


class MakerNotFoundError(Exception):
    """No maker identity / link / release matches (HTTP 404)."""


class MakerBlockedError(Exception):
    """The maker's state refuses the action: not onboarded, revoked,
    a release already pending, or nothing releasable (HTTP 409)."""


def normalize_creator_key(creator_public_key: str) -> str:
    """A creator public key, normalized: lowercase 64-char hex. The
    key is the maker identity, so anything malformed is refused here,
    before any lookup — a mistyped key must never resolve to a payout
    destination."""
    key = (creator_public_key or "").strip().lower()
    if not identity_crypto.is_valid_hex(key, identity_crypto.ED25519_PUBKEY_HEX_LEN):
        raise ValueError(
            "creator_public_key must be 64 hex characters (the maker's "
            "Ed25519 public key, as recorded on the identity file)"
        )
    return key


# ------------------------------------------------------------------ audit ---
def log_maker_payout_event(
    db: Session,
    *,
    event_type: str,
    actor: str,
    creator_public_key: str,
    stripe_account_id: str | None = None,
    release_id: str | None = None,
    payout_ids: list[str] | None = None,
    amount_cents: int | None = None,
    detail: str | None = None,
    commit: bool = False,
) -> MakerPayoutAudit:
    """Append one row to the maker-payout audit spine. Exactly one
    event per transition — callers write the event for the transition
    they just made, and only for that transition. The row is flushed,
    not committed, by default: it rides the caller's transaction so
    the event and the state change land atomically."""
    if event_type not in AUDIT_EVENT_TYPES:
        raise ValueError(f"unknown maker payout event type: {event_type!r}")
    verification._reject_pii_shaped(detail)
    row = MakerPayoutAudit(
        actor=actor,
        event_type=event_type,
        creator_public_key=creator_public_key,
        stripe_account_id=stripe_account_id,
        release_id=release_id,
        payout_ids=json.dumps(payout_ids) if payout_ids is not None else None,
        amount_cents=amount_cents,
        detail=detail,
    )
    db.add(row)
    db.flush()
    if commit:
        db.commit()
    return row


# -------------------------------------------------------------- resolution ---
def maker_identities(db: Session, creator_public_key: str) -> list[AgentIdentity]:
    """Every registered identity whose file the maker signed — the
    serials that resolve to this maker. Ordered by serial (registration
    order)."""
    key = normalize_creator_key(creator_public_key)
    return (
        db.query(AgentIdentity)
        .filter(AgentIdentity.creator_public_key == key)
        .order_by(AgentIdentity.serial)
        .all()
    )


def serials_for_maker(db: Session, creator_public_key: str) -> list[dict]:
    """The maker's serials: agent id + registry serial per identity."""
    return [
        {"agent_id": row.agent_id, "serial": row.serial, "maker": row.maker}
        for row in maker_identities(db, creator_public_key)
    ]


def _maker_agent_ids(db: Session, creator_public_key: str) -> list[str]:
    return [row.agent_id for row in maker_identities(db, creator_public_key)]


def _require_maker(db: Session, creator_public_key: str) -> list[AgentIdentity]:
    """The maker's identities, or 404: a maker identity with no
    registered serial cannot be linked — the link must name a real
    maker, proven by at least one signed identity file."""
    rows = maker_identities(db, creator_public_key)
    if not rows:
        raise MakerNotFoundError(
            "no registered identity carries this creator key — the maker "
            "must register at least one identity before a payout link "
            "can be created"
        )
    return rows


def _require_active_link(db: Session, creator_public_key: str) -> MakerPayoutAccount:
    """The maker's ACTIVE payout link, or an error naming the blocker:
    no link at all (404), or a revoked link (409 — re-link first)."""
    key = normalize_creator_key(creator_public_key)
    row = db.get(MakerPayoutAccount, key)
    if row is None:
        raise MakerNotFoundError(
            "no payout link for this maker — link a Stripe Connect "
            "account first (POST /billing/makers/link)"
        )
    if row.status != "active":
        raise MakerBlockedError(
            f"the payout link for this maker is {row.status} — re-link "
            "before requesting a release"
        )
    return row


# ------------------------------------------------------------------- link ---
def link_maker_account(
    db: Session,
    *,
    creator_public_key: str,
    email: str,
    display_name: str,
    stripe_account_id: str | None = None,
    actor: str = "admin",
) -> tuple[MakerPayoutAccount, bool]:
    """Link a maker identity to a Stripe Connect payout destination.

    With no stripe_account_id: create a fresh v2 recipient account
    (the same configuration as creator onboarding) for the maker.
    With one: verify the account exists in Stripe (retrieve) and
    record it — for a maker who already onboarded (e.g. as a human
    creator) and reuses that account. Either way the maker completes
    onboarding in Stripe's hosted flow; the link starts with
    onboarding_complete False until a status refresh sees
    stripe_transfers active.

    An existing ACTIVE link is returned unchanged (already_linked) —
    linking is idempotent, never a duplicate row. A REVOKED link is
    reactivated with the new destination and a fresh audit event.
    Returns (row, already_linked)."""
    key = normalize_creator_key(creator_public_key)
    identities = _require_maker(db, key)
    existing = db.get(MakerPayoutAccount, key)
    if existing is not None and existing.status == "active":
        return existing, True
    if stripe_account_id is not None:
        # Record an existing account: verify it exists in Stripe
        # before trusting the id — a typo must fail here, not at
        # payout time.
        account = billing._retrieve_recipient_account(stripe_account_id)
        account_id = billing._get(account, "id") or stripe_account_id
        transfers_status = billing._transfers_status_of(account)
    else:
        account = billing._create_recipient_account(email, display_name)
        account_id = account["id"]
        transfers_status = None
    maker_name = identities[0].maker
    if existing is not None:
        # Revoked link reactivated: new destination, fresh onboarding
        # state, same maker identity. The audit trail keeps both the
        # revoke and this re-link.
        existing.stripe_account_id = account_id
        existing.maker_name = maker_name
        existing.transfers_status = transfers_status
        existing.onboarding_complete = transfers_status == "active"
        existing.status = "active"
        existing.linked_by = actor
        existing.linked_at = utcnow()
        existing.revoked_at = None
        existing.revoked_reason = None
        row = existing
        detail = f"maker payout link reactivated, destination {account_id}"
    else:
        row = MakerPayoutAccount(
            creator_public_key=key,
            maker_name=maker_name,
            stripe_account_id=account_id,
            account_type="recipient",
            transfers_status=transfers_status,
            onboarding_complete=transfers_status == "active",
            status="active",
            linked_by=actor,
        )
        db.add(row)
        detail = f"maker payout link created, destination {account_id}"
    db.flush()
    log_maker_payout_event(
        db,
        event_type="maker_linked",
        actor=actor,
        creator_public_key=key,
        stripe_account_id=account_id,
        detail=detail,
    )
    db.commit()
    return row, False


def maker_onboarding_link(
    db: Session, creator_public_key: str, *, refresh_url: str, return_url: str
) -> dict:
    """Embedded onboarding link for the maker's Connect account (the
    same v2 account-link flow as creator onboarding). The maker
    finishes identity/bank details in Stripe's hosted flow; HeArt
    never sees them."""
    link = _require_active_link(db, creator_public_key)
    client = billing._v2_client()
    try:
        stripe_link = client.v2.core.account_links.create(
            account=link.stripe_account_id,
            use_case={
                "type": "account_onboarding",
                "account_onboarding": {
                    "refresh_url": refresh_url,
                    "return_url": return_url,
                },
            },
        )
    except Exception as e:
        raise billing.BillingError(
            f"Stripe Connect onboarding link failed: {e}"
        ) from e
    return {"onboarding_url": stripe_link["url"]}


def refresh_maker_status(db: Session, creator_public_key: str, *, actor: str = "admin") -> MakerPayoutAccount:
    """Re-read the maker's Connect account from Stripe: the
    stripe_transfers capability status is the check — the account can
    receive transfers only when it is active. Flips
    onboarding_complete on, never off (once Stripe reports the
    capability active, the maker is onboarded; a later capability loss
    is surfaced by transfers_status, and the approve step rechecks).
    Writes one audit event per refresh that changes anything."""
    link = _require_active_link(db, creator_public_key)
    account = billing._retrieve_recipient_account(link.stripe_account_id)
    transfers_status = billing._transfers_status_of(account)
    changed = transfers_status != link.transfers_status or (
        transfers_status == "active" and not link.onboarding_complete
    )
    link.transfers_status = transfers_status
    if transfers_status == "active":
        link.onboarding_complete = True
    if changed:
        log_maker_payout_event(
            db,
            event_type="maker_status_refreshed",
            actor=actor,
            creator_public_key=link.creator_public_key,
            stripe_account_id=link.stripe_account_id,
            detail=f"stripe_transfers={transfers_status}, onboarding_complete={link.onboarding_complete}",
        )
    db.commit()
    return link


def unlink_maker_account(
    db: Session, creator_public_key: str, *, reason: str, actor: str = "admin"
) -> MakerPayoutAccount:
    """Revoke the maker's payout link. Refused while a release is
    pending — the admin rejects that release first, so no approved
    money is ever left pointing at a dead link. Held shares stay held;
    a fresh link reactivates the maker."""
    verification.admin_reason_or_400(reason)
    link = _require_active_link(db, creator_public_key)
    pending = (
        db.query(MakerPayoutRelease)
        .filter(
            MakerPayoutRelease.creator_public_key == link.creator_public_key,
            MakerPayoutRelease.status == "pending",
        )
        .first()
    )
    if pending is not None:
        raise MakerBlockedError(
            f"release {pending.id} is still pending — reject it before "
            "unlinking, so no approved money points at a dead link"
        )
    link.status = "revoked"
    link.revoked_at = utcnow()
    link.revoked_reason = reason
    log_maker_payout_event(
        db,
        event_type="maker_unlinked",
        actor=actor,
        creator_public_key=link.creator_public_key,
        stripe_account_id=link.stripe_account_id,
        detail=f"maker payout link revoked: {reason}",
    )
    db.commit()
    return link


# ------------------------------------------------------------ releasable ---
def _pending_release_row_ids(db: Session, creator_public_key: str) -> set[str]:
    """Payout row ids already frozen inside a pending release for this
    maker — locked out of any new request, so a row can never be
    promised twice."""
    key = normalize_creator_key(creator_public_key)
    pending_ids = [
        r.id
        for r in db.query(MakerPayoutRelease)
        .filter(
            MakerPayoutRelease.creator_public_key == key,
            MakerPayoutRelease.status == "pending",
        )
        .all()
    ]
    if not pending_ids:
        return set()
    return {
        item.payout_id
        for item in db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id.in_(pending_ids))
        .all()
    }


def releasable_rows(db: Session, creator_public_key: str) -> list[Payout]:
    """The held ledger rows a release may pay out for this maker:
    creator-kind AI rows, status held or failed (a failed transfer is
    retryable through the same approval gate), on the Stripe rail
    only. PayPal-rail rows (invoice id 'paypal:...') are NEVER
    releasable here — that money sits in HeArt's PayPal account, not
    in Stripe, and a Stripe Transfer would draw on money Stripe never
    received. Rows frozen in a pending release are excluded. Oldest
    first — the release pays the oldest shares first."""
    agent_ids = _maker_agent_ids(db, creator_public_key)
    if not agent_ids:
        return []
    locked = _pending_release_row_ids(db, creator_public_key)
    rows = (
        db.query(Payout)
        .filter(
            Payout.creator_agent_id.in_(agent_ids),
            Payout.kind == "creator",
            Payout.creator_kind == "ai",
            Payout.status.in_(("held", "failed")),
        )
        .order_by(Payout.created_at)
        .all()
    )
    return [
        row
        for row in rows
        if row.id not in locked
        and not row.stripe_invoice_id.startswith(billing.PAYPAL_INVOICE_PREFIX)
    ]


def maker_balances(db: Session, creator_public_key: str) -> dict:
    """Held vs. released for one maker — the view a maker (or an
    admin) uses to see what is waiting and what has been paid. All
    totals are ledger sums over the maker's serials; the ledger is
    the source of truth, so these numbers always reconcile with the
    payout rows themselves."""
    key = normalize_creator_key(creator_public_key)
    agent_ids = _maker_agent_ids(db, key)
    rows = (
        db.query(Payout)
        .filter(
            Payout.creator_agent_id.in_(agent_ids),
            Payout.kind == "creator",
            Payout.creator_kind == "ai",
        )
        .all()
        if agent_ids
        else []
    )
    stripe_rows = [
        row
        for row in rows
        if not row.stripe_invoice_id.startswith(billing.PAYPAL_INVOICE_PREFIX)
    ]
    held = sum(r.amount_cents for r in stripe_rows if r.status == "held")
    failed = sum(r.amount_cents for r in stripe_rows if r.status == "failed")
    released = sum(r.amount_cents for r in stripe_rows if r.status == "transferred")
    pending_rows = releasable_rows(db, key)
    pending_locked = sum(
        item.amount_cents
        for item in db.query(MakerPayoutReleaseItem)
        .join(
            MakerPayoutRelease,
            MakerPayoutRelease.id == MakerPayoutReleaseItem.release_id,
        )
        .filter(
            MakerPayoutRelease.creator_public_key == key,
            MakerPayoutRelease.status == "pending",
            MakerPayoutReleaseItem.status == "pending",
        )
        .all()
    )
    link = db.get(MakerPayoutAccount, key)
    serials = serials_for_maker(db, key)
    return {
        "creator_public_key": key,
        "maker_name": link.maker_name if link is not None else (serials[0]["maker"] if serials else None),
        "serials": serials,
        "linked": link is not None and link.status == "active",
        "stripe_account_id": link.stripe_account_id if link is not None else None,
        "onboarding_complete": bool(link is not None and link.onboarding_complete),
        "held_cents": held,
        "failed_cents": failed,
        "released_cents": released,
        "pending_release_cents": pending_locked,
        "releasable_cents": sum(r.amount_cents for r in pending_rows),
        "releasable_rows": len(pending_rows),
        "paypal_held_cents": sum(
            r.amount_cents
            for r in rows
            if r.status == "held"
            and r.stripe_invoice_id.startswith(billing.PAYPAL_INVOICE_PREFIX)
        ),
    }


# -------------------------------------------------------------- releases ---
def request_release(
    db: Session, creator_public_key: str, *, actor: str = "admin"
) -> MakerPayoutRelease:
    """Freeze a pending release: the exact releasable rows + total for
    this maker, locked against double-request. Requires an active link
    AND completed onboarding — a release is never requested to a
    destination that cannot receive it. Moves NO money: the release
    waits for the admin approve step. One pending release per maker
    (enforced here and by a partial unique index)."""
    key = normalize_creator_key(creator_public_key)
    link = _require_active_link(db, key)
    if not link.onboarding_complete:
        raise MakerBlockedError(
            "the maker's Connect onboarding is not complete — finish "
            "onboarding (stripe_transfers active) before requesting a "
            "release"
        )
    existing_pending = (
        db.query(MakerPayoutRelease)
        .filter(
            MakerPayoutRelease.creator_public_key == key,
            MakerPayoutRelease.status == "pending",
        )
        .first()
    )
    if existing_pending is not None:
        raise MakerBlockedError(
            f"release {existing_pending.id} is already pending for this "
            "maker — approve or reject it before requesting another"
        )
    rows = releasable_rows(db, key)
    if not rows:
        raise MakerBlockedError(
            "nothing releasable for this maker — no held Stripe-rail "
            "shares on their serials"
        )
    total = sum(row.amount_cents for row in rows)
    release = MakerPayoutRelease(
        creator_public_key=key,
        stripe_account_id=link.stripe_account_id,
        status="pending",
        total_cents=total,
        held_before_cents=total,
        requested_by=actor,
    )
    db.add(release)
    db.flush()
    for row in rows:
        db.add(
            MakerPayoutReleaseItem(
                release_id=release.id,
                payout_id=row.id,
                amount_cents=row.amount_cents,
                status="pending",
            )
        )
    db.flush()
    log_maker_payout_event(
        db,
        event_type="release_requested",
        actor=actor,
        creator_public_key=key,
        stripe_account_id=link.stripe_account_id,
        release_id=release.id,
        payout_ids=[row.id for row in rows],
        amount_cents=total,
        detail=f"release requested: {len(rows)} held rows, {total} cents",
    )
    db.commit()
    return release


def _reconcile_release(db: Session, release: MakerPayoutRelease) -> tuple[bool, str]:
    """The exact invariant: every item resolved exactly one way, the
    frozen total equals released + failed, and every transferred
    item's ledger row agrees (status transferred, same transfer id,
    same amount). Returns (ok, note). A failed reconciliation is
    flagged loudly — never silently accepted — but money already
    moved is never un-moved by a check."""
    items = (
        db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id == release.id)
        .all()
    )
    item_total = sum(item.amount_cents for item in items)
    released = sum(i.amount_cents for i in items if i.status == "transferred")
    failed = sum(i.amount_cents for i in items if i.status == "failed")
    pending = [i for i in items if i.status == "pending"]
    if pending:
        return False, f"{len(pending)} items still pending after execution"
    if item_total != release.total_cents:
        return False, f"item total {item_total} != frozen total {release.total_cents}"
    if released + failed != release.total_cents:
        return False, f"released {released} + failed {failed} != total {release.total_cents}"
    if released != release.released_cents or failed != release.failed_cents:
        return False, "release outcome totals disagree with item totals"
    for item in items:
        row = db.get(Payout, item.payout_id)
        if row is None:
            return False, f"ledger row {item.payout_id} missing"
        if row.amount_cents != item.amount_cents:
            return False, f"ledger row {item.payout_id} amount changed since request"
        if item.status == "transferred":
            if row.status != "transferred" or row.stripe_transfer_id != item.stripe_transfer_id:
                return False, f"ledger row {item.payout_id} disagrees with its item"
        elif item.status == "failed" and row.status != "failed":
            return False, f"ledger row {item.payout_id} disagrees with its item"
    return True, f"reconciled: {released} released + {failed} failed = {release.total_cents} total"


def approve_release(
    db: Session, release_id: str, *, reason: str, actor: str = "admin"
) -> MakerPayoutRelease:
    """THE approval gate: approve a pending release AND execute its
    transfers to the maker's linked Connect account. This is the ONLY
    code path that turns a held AI share into a Stripe Transfer.

    Fail-closed rechecks at execution time: the release must still be
    pending, the link must still be active AND onboarding-complete,
    and the destination must still match the frozen snapshot (a
    re-link to a different account voids the request — reject and
    re-request). The reason is REQUIRED and PII-checked: an approval
    without a recorded reason is refused.

    Execution is item-idempotent: each item commits as it lands, so a
    crash mid-batch can never lose a completed transfer — a re-approve
    skips transferred items and finishes the rest. A failed transfer
    marks its item + ledger row failed (retryable via a NEW release
    request through the same gate) and never aborts the batch. The
    release ends 'released' when every item transferred, 'failed'
    when any item failed — with the reconciliation result recorded
    either way. Two audit events: release_approved (the decision +
    reason) and release_executed / release_failed (the outcome)."""
    verification.admin_reason_or_400(reason)
    release = db.get(MakerPayoutRelease, release_id)
    if release is None:
        raise MakerNotFoundError(f"no release {release_id}")
    if release.status != "pending":
        raise MakerBlockedError(
            f"release {release_id} is {release.status} — only a pending "
            "release can be approved"
        )
    link = _require_active_link(db, release.creator_public_key)
    if not link.onboarding_complete:
        raise MakerBlockedError(
            "the maker's Connect onboarding is not complete — the "
            "release cannot execute to a destination that cannot "
            "receive transfers"
        )
    if link.stripe_account_id != release.stripe_account_id:
        raise MakerBlockedError(
            "the maker's payout destination changed since this release "
            "was requested — reject it and request a fresh release to "
            "the current destination"
        )
    release.approved_by = actor
    release.approved_at = utcnow()
    release.approval_reason = reason
    log_maker_payout_event(
        db,
        event_type="release_approved",
        actor=actor,
        creator_public_key=release.creator_public_key,
        stripe_account_id=release.stripe_account_id,
        release_id=release.id,
        amount_cents=release.total_cents,
        detail=f"release approved: {reason}",
    )
    db.flush()
    items = (
        db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id == release.id)
        .order_by(MakerPayoutReleaseItem.created_at)
        .all()
    )
    for item in items:
        if item.status != "pending":
            continue  # crash-recovery: already resolved by an earlier attempt
        row = db.get(Payout, item.payout_id)
        if row is None or row.amount_cents != item.amount_cents:
            # The ledger moved under the frozen request — fail the
            # item loudly instead of paying the wrong amount.
            item.status = "failed"
            item.error = "ledger row missing or amount changed since request"
            db.commit()
            continue
        try:
            transfer = billing.create_creator_transfer(
                db,
                row.creator_agent_id,
                item.amount_cents,
                currency=row.currency,
                stripe_invoice_id=row.stripe_invoice_id,
                destination_account_id=release.stripe_account_id,
                extra_metadata={
                    "release_id": release.id,
                    "maker_key": release.creator_public_key,
                },
            )
        except (billing.BillingError, billing.BillingNotConfigured, ValueError) as e:
            item.status = "failed"
            item.error = f"transfer failed: {e}"
            row.status = "failed"
            row.note = f"maker release transfer failed: {e}"
            db.commit()
            continue
        item.status = "transferred"
        item.stripe_transfer_id = transfer["transfer_id"]
        # The creator is still the AI (creator_kind stays 'ai') — the
        # money went to its MAKER. The note + audit record say so.
        row.status = "transferred"
        row.stripe_transfer_id = transfer["transfer_id"]
        row.note = f"released to maker via approved release {release.id}"
        db.commit()  # per item: a completed transfer is never lost to a crash
    # Re-read the final state and reconcile.
    db.refresh(release)
    items = (
        db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id == release.id)
        .all()
    )
    release.released_cents = sum(i.amount_cents for i in items if i.status == "transferred")
    release.failed_cents = sum(i.amount_cents for i in items if i.status == "failed")
    release.held_after_cents = sum(r.amount_cents for r in releasable_rows(db, release.creator_public_key))
    ok, note = _reconcile_release(db, release)
    release.reconciled = ok
    release.status = "released" if release.failed_cents == 0 else "failed"
    log_maker_payout_event(
        db,
        event_type="release_executed" if release.status == "released" else "release_failed",
        actor=actor,
        creator_public_key=release.creator_public_key,
        stripe_account_id=release.stripe_account_id,
        release_id=release.id,
        payout_ids=[i.payout_id for i in items],
        amount_cents=release.released_cents,
        detail=(
            f"release {release.status}: {release.released_cents} cents "
            f"released, {release.failed_cents} cents failed; {note}"
        ),
    )
    db.commit()
    return release


def reject_release(
    db: Session, release_id: str, *, reason: str, actor: str = "admin"
) -> MakerPayoutRelease:
    """Reject a pending release with a reason. Moves NO money; the
    rows stay held/failed and can be requested again later. A
    rejected release can never be approved afterwards."""
    verification.admin_reason_or_400(reason)
    release = db.get(MakerPayoutRelease, release_id)
    if release is None:
        raise MakerNotFoundError(f"no release {release_id}")
    if release.status != "pending":
        raise MakerBlockedError(
            f"release {release_id} is {release.status} — only a pending "
            "release can be rejected"
        )
    release.status = "rejected"
    release.rejected_by = actor
    release.rejected_at = utcnow()
    release.rejection_reason = reason
    log_maker_payout_event(
        db,
        event_type="release_rejected",
        actor=actor,
        creator_public_key=release.creator_public_key,
        stripe_account_id=release.stripe_account_id,
        release_id=release.id,
        amount_cents=release.total_cents,
        detail=f"release rejected: {reason}",
    )
    db.commit()
    return release


# ------------------------------------------------------------------ views ---
def release_to_dict(db: Session, release: MakerPayoutRelease) -> dict:
    """One release as the API returns it, with its frozen items."""
    items = (
        db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id == release.id)
        .order_by(MakerPayoutReleaseItem.created_at)
        .all()
    )
    return {
        "id": release.id,
        "creator_public_key": release.creator_public_key,
        "stripe_account_id": release.stripe_account_id,
        "status": release.status,
        "total_cents": release.total_cents,
        "released_cents": release.released_cents,
        "failed_cents": release.failed_cents,
        "held_before_cents": release.held_before_cents,
        "held_after_cents": release.held_after_cents,
        "reconciled": release.reconciled,
        "requested_by": release.requested_by,
        "requested_at": release.requested_at.isoformat() if release.requested_at else None,
        "approved_by": release.approved_by,
        "approved_at": release.approved_at.isoformat() if release.approved_at else None,
        "approval_reason": release.approval_reason,
        "rejected_by": release.rejected_by,
        "rejected_at": release.rejected_at.isoformat() if release.rejected_at else None,
        "rejection_reason": release.rejection_reason,
        "items": [
            {
                "id": item.id,
                "payout_id": item.payout_id,
                "amount_cents": item.amount_cents,
                "status": item.status,
                "stripe_transfer_id": item.stripe_transfer_id,
                "error": item.error,
            }
            for item in items
        ],
    }


def maker_link_to_dict(link: MakerPayoutAccount) -> dict:
    """One maker payout link as the API returns it."""
    return {
        "creator_public_key": link.creator_public_key,
        "maker_name": link.maker_name,
        "stripe_account_id": link.stripe_account_id,
        "account_type": link.account_type,
        "transfers_status": link.transfers_status,
        "onboarding_complete": link.onboarding_complete,
        "status": link.status,
        "linked_by": link.linked_by,
        "linked_at": link.linked_at.isoformat() if link.linked_at else None,
        "revoked_at": link.revoked_at.isoformat() if link.revoked_at else None,
        "revoked_reason": link.revoked_reason,
    }


def audit_to_dict(row: MakerPayoutAudit) -> dict:
    """One audit row as the API returns it."""
    return {
        "id": row.id,
        "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
        "actor": row.actor,
        "event_type": row.event_type,
        "creator_public_key": row.creator_public_key,
        "stripe_account_id": row.stripe_account_id,
        "release_id": row.release_id,
        "payout_ids": json.loads(row.payout_ids) if row.payout_ids else None,
        "amount_cents": row.amount_cents,
        "detail": row.detail,
    }


def list_audit_events(
    db: Session, creator_public_key: str, *, limit: int = 100
) -> list[MakerPayoutAudit]:
    """The maker's audit trail, newest first. The accountability
    record for every link and every release decision."""
    key = normalize_creator_key(creator_public_key)
    return (
        db.query(MakerPayoutAudit)
        .filter(MakerPayoutAudit.creator_public_key == key)
        .order_by(MakerPayoutAudit.occurred_at.desc())
        .limit(limit)
        .all()
    )
