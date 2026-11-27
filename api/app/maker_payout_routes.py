# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Maker-collects payout endpoints (John's call, Nov 12, 2026).

  POST /billing/makers/link                        — link a maker identity
                                                     (creator key) to a Stripe
                                                     Connect account [admin]
  POST /billing/makers/{key}/onboarding-link       — embedded onboarding link
                                                     for the maker's account [admin]
  GET  /billing/makers/{key}/status                — Connect status, refreshed
                                                     from Stripe [admin]
  POST /billing/makers/{key}/unlink                — revoke the link [admin]
  GET  /billing/makers/{key}/payouts               — held vs. released for
                                                     the maker [admin, or an agent
                                                     whose identity file carries
                                                     the creator key]
  GET  /billing/makers/{key}/audit                 — the maker's payout audit
                                                     trail [admin]
  POST /billing/makers/{key}/releases              — request a release:
                                                     freeze the releasable held
                                                     rows into a pending batch
                                                     (moves NO money) [admin]
  GET  /billing/makers/releases/{release_id}       — one release + items [admin]
  POST /billing/makers/releases/{release_id}/approve — THE approval gate:
                                                     approve with a reason AND
                                                     execute the transfers [admin]
  POST /billing/makers/releases/{release_id}/reject  — reject with a reason
                                                     (rows stay held) [admin]

NO automatic payouts: the approve endpoint is the ONLY code path that
turns a held AI share into a Stripe Transfer, and it requires an admin
token plus a recorded reason. The invoice re-processing path never
releases AI rows, with or without a maker link.
"""

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from . import billing, maker_payouts
from .auth import get_current_key, require_admin
from .config import settings
from .db import get_db
from .models import AgentIdentity, MakerPayoutRelease
from .ratelimit import RateLimiter
from .schemas import (
    ConnectLinkIn,
    ConnectLinkOut,
    MakerLinkIn,
    MakerLinkOut,
    MakerPayoutAuditOut,
    MakerPayoutsOut,
    MakerReleaseOut,
    MakerReleaseReasonIn,
    MakerStatusOut,
)

router = APIRouter(prefix="/billing/makers", tags=["billing"])
limiter = RateLimiter(settings.RATE_LIMIT_PER_HOUR, 3600)


def _maker_error(e: Exception) -> HTTPException:
    if isinstance(e, maker_payouts.MakerNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    if isinstance(e, maker_payouts.MakerBlockedError):
        return HTTPException(status.HTTP_409_CONFLICT, str(e))
    if isinstance(e, billing.BillingNotConfigured):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e))
    if isinstance(e, billing.BillingError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, str(e))
    if isinstance(e, ValueError):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    raise e


def _maker_viewer(
    creator_public_key: str,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> str:
    """Who may read one maker's payout summary: an admin (token wins),
    or an agent whose registered identity file carries this creator
    key — the maker reading their own numbers through one of their
    agents. Anyone else gets 403; no usable credential at all gets
    401. Agent callers are rate-limited like every other keyed route."""
    if x_admin_token and hmac.compare_digest(x_admin_token, settings.ADMIN_TOKEN):
        return "admin"
    key = get_current_key(authorization, db)  # 401 on a missing/unknown key
    ok, retry_after = limiter.check(key.key_hash)
    if not ok:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"rate limit exceeded: {settings.RATE_LIMIT_PER_HOUR} requests/hour per key",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )
    try:
        normalized = maker_payouts.normalize_creator_key(creator_public_key)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    identity = db.get(AgentIdentity, key.agent_id)
    if identity is None or identity.creator_public_key != normalized:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "this maker summary is visible only to the maker (an agent "
            "whose identity file carries the creator key) or an admin",
        )
    return key.agent_id


# ------------------------------------------------------------------- link ---
@router.post("/link", response_model=MakerLinkOut, status_code=status.HTTP_201_CREATED)
def link_maker(
    body: MakerLinkIn,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Link a maker identity to a Stripe Connect payout destination.
    With no stripe_account_id, a fresh v2 recipient account is created;
    with one, that existing account is verified against Stripe and
    recorded. The maker completes onboarding in Stripe's hosted flow.
    Idempotent: an existing active link is returned unchanged."""
    try:
        row, already_linked = maker_payouts.link_maker_account(
            db,
            creator_public_key=body.creator_public_key,
            email=body.email,
            display_name=body.display_name,
            stripe_account_id=body.stripe_account_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _maker_error(e)
    out = maker_payouts.maker_link_to_dict(row)
    out["already_linked"] = already_linked
    return MakerLinkOut(**out)


@router.post("/{creator_public_key}/onboarding-link", response_model=ConnectLinkOut)
def maker_onboarding_link(
    creator_public_key: str,
    body: ConnectLinkIn,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Embedded onboarding link for the maker's Connect account. The
    maker finishes identity/bank details in Stripe's hosted flow."""
    try:
        return ConnectLinkOut(
            **maker_payouts.maker_onboarding_link(
                db,
                creator_public_key,
                refresh_url=body.refresh_url,
                return_url=body.return_url,
            )
        )
    except Exception as e:
        raise _maker_error(e)


@router.get("/{creator_public_key}/status", response_model=MakerStatusOut)
def maker_status(
    creator_public_key: str,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """The maker's Connect state, refreshed from Stripe: the
    stripe_transfers capability status is the check — the account can
    receive transfers only when it is active."""
    try:
        row = maker_payouts.refresh_maker_status(db, creator_public_key)
    except Exception as e:
        raise _maker_error(e)
    return MakerStatusOut(
        creator_public_key=row.creator_public_key,
        maker_name=row.maker_name,
        stripe_account_id=row.stripe_account_id,
        transfers_status=row.transfers_status,
        onboarding_complete=row.onboarding_complete,
        status=row.status,
    )


@router.post("/{creator_public_key}/unlink", response_model=MakerStatusOut)
def maker_unlink(
    creator_public_key: str,
    body: MakerReleaseReasonIn,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Revoke the maker's payout link (reason required). Refused while
    a release is pending — reject that release first. Held shares stay
    held; a fresh link reactivates the maker."""
    try:
        row = maker_payouts.unlink_maker_account(
            db, creator_public_key, reason=body.reason
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _maker_error(e)
    return MakerStatusOut(
        creator_public_key=row.creator_public_key,
        maker_name=row.maker_name,
        stripe_account_id=row.stripe_account_id,
        transfers_status=row.transfers_status,
        onboarding_complete=row.onboarding_complete,
        status=row.status,
    )


# ------------------------------------------------------------------ views ---
@router.get("/{creator_public_key}/payouts", response_model=MakerPayoutsOut)
def maker_payouts_view(
    creator_public_key: str,
    _viewer: str = Depends(_maker_viewer),
    db: Session = Depends(get_db),
):
    """Held vs. released for one maker, summed from the ledger over
    all of the maker's serials. PayPal-rail held shares are shown
    separately and are never releasable to Stripe."""
    try:
        balances = maker_payouts.maker_balances(db, creator_public_key)
    except Exception as e:
        raise _maker_error(e)
    return MakerPayoutsOut(**balances)


@router.get("/{creator_public_key}/audit", response_model=list[MakerPayoutAuditOut])
def maker_audit_view(
    creator_public_key: str,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """The maker's payout audit trail, newest first: every link,
    request, approval, rejection, execution, and failure. PII-free."""
    try:
        rows = maker_payouts.list_audit_events(db, creator_public_key)
    except Exception as e:
        raise _maker_error(e)
    return [MakerPayoutAuditOut(**maker_payouts.audit_to_dict(r)) for r in rows]


# --------------------------------------------------------------- releases ---
@router.post(
    "/{creator_public_key}/releases",
    response_model=MakerReleaseOut,
    status_code=status.HTTP_201_CREATED,
)
def request_maker_release(
    creator_public_key: str,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Request a release: freeze the maker's releasable held rows
    (Stripe-rail AI shares on their serials) into a pending batch.
    Moves NO money — the batch waits for the approve step. Requires
    an active link AND completed onboarding; one pending release per
    maker."""
    try:
        release = maker_payouts.request_release(db, creator_public_key)
    except Exception as e:
        raise _maker_error(e)
    return MakerReleaseOut(**maker_payouts.release_to_dict(db, release))


@router.get("/releases/{release_id}", response_model=MakerReleaseOut)
def get_maker_release(
    release_id: str,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """One release + its frozen items."""
    release = db.get(MakerPayoutRelease, release_id)
    if release is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no release {release_id}"
        )
    return MakerReleaseOut(**maker_payouts.release_to_dict(db, release))


@router.post("/releases/{release_id}/approve", response_model=MakerReleaseOut)
def approve_maker_release(
    release_id: str,
    body: MakerReleaseReasonIn,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """THE approval gate: approve a pending release WITH A REASON and
    execute its Stripe Transfers to the maker's linked Connect
    account. This is the ONLY code path that turns a held AI share
    into a transfer. The link, onboarding, and destination are
    rechecked at execution time; a failed transfer marks its row
    failed (retryable via a new release) and never aborts the batch;
    the release reconciles exactly or says so."""
    try:
        release = maker_payouts.approve_release(db, release_id, reason=body.reason)
    except HTTPException:
        raise
    except Exception as e:
        raise _maker_error(e)
    return MakerReleaseOut(**maker_payouts.release_to_dict(db, release))


@router.post("/releases/{release_id}/reject", response_model=MakerReleaseOut)
def reject_maker_release(
    release_id: str,
    body: MakerReleaseReasonIn,
    _admin: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Reject a pending release with a reason. Moves NO money; the
    rows stay held and can be requested again later. A rejected
    release can never be approved afterwards."""
    try:
        release = maker_payouts.reject_release(db, release_id, reason=body.reason)
    except HTTPException:
        raise
    except Exception as e:
        raise _maker_error(e)
    return MakerReleaseOut(**maker_payouts.release_to_dict(db, release))
