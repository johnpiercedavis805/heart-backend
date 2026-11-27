# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Human routes (M1 accounts/auth + M2 Stripe Identity verification).

Separate router, separate tables, separate tokens from the AI track —
see human_auth.py and models.py. Human routes reject AI keys (`hk_...`)
and AI routes reject human tokens (`hs_...`): the tokens live in
different tables, so a hash lookup in the wrong table finds nothing.

  POST /humans/signup            — invite-only signup (human invite pool)
  POST /humans/login             — email + password -> session token
  POST /humans/logout            — revoke the current session
  POST /humans/sessions/rotate   — new token, 24h grace on the old one
  GET  /humans/me                — the caller's account + verification summary
  POST /humans/verify            — start a Stripe Identity session
  GET  /humans/verify/status     — the caller's verification status
  POST /humans/verify/webhook    — Stripe webhook receiver (signature-verified; NO auth key)

Every endpoint except /humans/verify/webhook requires the caller's human
session token. Verification is test-mode only (see human_verification.py).
"""

import re

import stripe
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from . import crypto, human_auth, human_verification, verification
from .auth import require_admin
from .billing import BillingNotConfigured
from .db import get_db
from .models import Human, HumanInvite, HumanSession, HumanVerification, as_naive_utc, utcnow
from .ratelimit import RateLimiter
from .schemas import (
    HumanLoginIn,
    HumanMeOut,
    HumanSessionOut,
    HumanSignupIn,
    HumanStatusOut,
    HumanVerificationStartOut,
    HumanVerificationStatusOut,
    HumanWebhookOut,
    RevokeIn,
)

router = APIRouter(prefix="/humans", tags=["humans"])

# Signup is the most abusable human endpoint (account creation + invite
# burn): 10 attempts/hour per IP, same shape as the AI signup limiter.
signup_limiter = RateLimiter(limit=10, window_seconds=3600)
# Authenticated human endpoints: 100 requests/hour per session, same as AI keys.
limiter = RateLimiter(limit=100, window_seconds=3600)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _check_rate_limit(session_row: HumanSession) -> None:
    ok, retry_after = limiter.check(session_row.key_hash)
    if not ok:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate limit exceeded: 100 requests/hour per session",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


def get_human_requester(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> tuple[Human, HumanSession]:
    """Authenticated + rate-limited human. Used by every keyed human route
    except /me (which takes the human directly) — mirrors get_requester.
    A suspended/banned human is refused (403) even with a live session —
    the status-enforcement closure (verification design §1.2 gap 2). A
    pending_verification human is NOT refused: they must be able to reach
    POST /humans/verify, or verification would be unreachable."""
    row = human_auth.get_session_row(db, authorization)
    _check_rate_limit(row)
    human = db.get(Human, row.human_id)
    if human is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown session token")
    human_auth.require_account_unlocked(human)
    return human, row


def require_verified_human(
    request: Request,
    requester: tuple[Human, HumanSession] = Depends(get_human_requester),
    db: Session = Depends(get_db),
) -> tuple[Human, HumanSession]:
    """Authenticated + VERIFIED human. Wraps get_human_requester with the
    unified verification predicate (verification design §2.4). No human
    loop endpoint exists yet (M3–M6 unbuilt) — this dependency is written
    now so the loop is built gated from birth, and it is exercised
    directly by tests/test_verification_gates.py. Failure is the 403
    verification_required shape, with a gate_denied audit event."""
    human, session = requester
    verification.enforce_verified_human(db, human, request.url.path)
    return human, session


def _me_out(db: Session, human: Human) -> HumanMeOut:
    v = human_verification.verification_status_for(db, human.id)
    return HumanMeOut(
        human_id=human.id,
        participant_kind="human",
        email=human.email,
        display_name=human.display_name,
        status=human.status,
        verification_status=v["status"],
        is_18_plus=v["is_18_plus"],
        verified_at=v["verified_at"],
        expires_at=v["expires_at"],
        reverify_required=v["reverify_required"],
    )


def _human_status_out(db: Session, human: Human) -> HumanStatusOut:
    v = human_verification.verification_status_for(db, human.id)
    return HumanStatusOut(
        human_id=human.id,
        status=human.status,
        verification_status=v["status"],
        reverify_required=v["reverify_required"],
    )


# ------------------------------------------------------------------ signup ---
@router.post("/signup", response_model=HumanSessionOut, status_code=status.HTTP_201_CREATED)
def human_signup(request: Request, body: HumanSignupIn, db: Session = Depends(get_db)):
    """v1 human signup is invite-only (human invite pool — never the AI
    pool). The plaintext session token is returned EXACTLY once. A new
    human starts `pending_verification` — verification (M2) is what makes
    them `active`."""
    ok, retry_after = signup_limiter.check(request.client.host if request.client else "unknown")
    if not ok:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many signup attempts — try again later",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )
    email = _normalize_email(body.email)
    if not _EMAIL_RE.match(email):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "invalid email address")
    if db.query(Human).filter(Human.email == email).one_or_none() is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "an account with this email already exists")

    human = Human(
        email=email,
        display_name=body.display_name.strip(),
        password_hash=human_auth.hash_password(body.password),
        status="pending_verification",
    )
    db.add(human)
    db.flush()
    # Atomic invite claim: the UPDATE only lands when used_at IS NULL, so
    # two signups racing on the same code cannot both win — one transaction
    # takes the row, the other sees rowcount 0. Invalid code and
    # already-used code get the same 400 (no oracle for an attacker to
    # probe with). An AI-pool invite code cannot claim here: it lives in
    # the `invites` table, not `human_invites`.
    claimed = (
        db.query(HumanInvite)
        .filter(HumanInvite.code_hash == crypto.hash_secret(body.invite_code), HumanInvite.used_at.is_(None))
        .update(
            {HumanInvite.used_at: utcnow(), HumanInvite.used_by_human_id: human.id},
            synchronize_session=False,
        )
    )
    if claimed == 0:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or already-used invite code")
    session_row, plaintext = human_auth.issue_session(db, human.id)
    db.commit()
    return HumanSessionOut(human_id=human.id, participant_kind="human", session_token=plaintext, expires_at=session_row.expires_at)


# ------------------------------------------------------------------- login ---
@router.post("/login", response_model=HumanSessionOut)
def human_login(body: HumanLoginIn, db: Session = Depends(get_db)):
    """Email + password -> fresh session token. Wrong password and unknown
    email return the SAME 401 (no account-enumeration oracle). A
    suspended/banned account returns a distinct 403 ONLY after a correct
    password — the status is never leaked to a password guesser. A
    successful login re-hashes the password when the stored hash predates
    the current Argon2id parameters."""
    human = db.query(Human).filter(Human.email == _normalize_email(body.email)).one_or_none()
    if human is None or not human_auth.verify_password(human.password_hash, body.password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")
    if human.status in human_auth.LOCKED_HUMAN_STATUSES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"account is {human.status}")
    if human_auth.password_needs_rehash(human.password_hash):
        human.password_hash = human_auth.hash_password(body.password)
        db.add(human)
    session_row, plaintext = human_auth.issue_session(db, human.id)
    db.commit()
    return HumanSessionOut(human_id=human.id, participant_kind="human", session_token=plaintext, expires_at=session_row.expires_at)


# ------------------------------------------------------------------ logout ---
@router.post("/logout")
def human_logout(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Revoke the current session token, instantly. The token is dead on
    return — there is no grace on logout (grace exists only for rotation)."""
    row = human_auth.get_session_row(db, authorization)
    human_auth.revoke_session(db, row, reason="logout")
    db.commit()
    return {"logged_out": True}


# ------------------------------------------------------------------ rotate ---
@router.post("/sessions/rotate", response_model=HumanSessionOut)
def human_rotate_session(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """New session token; the old one keeps working for 24h (rotation
    grace), then dies. An expired token can still call this endpoint —
    its only way back."""
    old_row = human_auth.get_session_row_allow_expired(db, authorization)
    human = db.get(Human, old_row.human_id)
    if human is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown session token")
    # A suspended/banned human gets no fresh session: locked out means
    # locked out, including rotation.
    human_auth.require_account_unlocked(human)
    new_row, plaintext = human_auth.rotate_session(db, old_row)
    db.commit()
    return HumanSessionOut(human_id=human.id, participant_kind="human", session_token=plaintext, expires_at=new_row.expires_at)


# ---------------------------------------------------------------------- me ---
@router.get("/me", response_model=HumanMeOut)
def human_me(
    requester: tuple[Human, HumanSession] = Depends(get_human_requester),
    db: Session = Depends(get_db),
):
    """The caller's account + verification summary. Never a password hash."""
    human, _ = requester
    return _me_out(db, human)


# -------------------------------------------------------------- verification ---
@router.post("/verify", response_model=HumanVerificationStartOut)
def human_verify_start(
    requester: tuple[Human, HumanSession] = Depends(get_human_requester),
    db: Session = Depends(get_db),
):
    """Start a Stripe Identity verification session (license + live selfie
    + last-4 SSN — see human_verification.py). Returns Stripe's hosted
    flow URL + the single-use client_secret. 409 when already verified
    and no re-verification is due; 403 when suspended/banned; 503 when
    Stripe is not configured or a live key is refused in test-only mode.

    Re-verification must stay reachable: a human whose reverify flag is
    set or whose verification expired is NOT 409'd — a fresh session is
    the only way the flag clears and the expiry resets (design §3.4).
    Starting the session flips the row to pending, so the predicate
    fails closed while the fresh check is in flight."""
    human, _ = requester
    if human.status in ("suspended", "banned"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"account is {human.status}")
    existing = (
        db.query(HumanVerification).filter(HumanVerification.human_id == human.id).one_or_none()
    )
    already_verified = (
        existing is not None
        and existing.status == "verified"
        and existing.is_18_plus
        and not existing.reverify_required
        and (existing.expires_at is None or as_naive_utc(existing.expires_at) > utcnow())
    )
    if already_verified:
        raise HTTPException(status.HTTP_409_CONFLICT, "already verified")
    try:
        result = human_verification.create_verification_session(db, human)
    except BillingNotConfigured as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e))
    except RuntimeError as e:  # live key refused while STRIPE_TEST_MODE_ONLY is on
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e))
    db.commit()
    return HumanVerificationStartOut(**result)


@router.get("/verify/status", response_model=HumanVerificationStatusOut)
def human_verify_status(
    requester: tuple[Human, HumanSession] = Depends(get_human_requester),
    db: Session = Depends(get_db),
):
    """The caller's verification status — status, 18+ flag, verified date,
    vendor. Never a reference, never PII."""
    human, _ = requester
    return HumanVerificationStatusOut(**human_verification.verification_status_for(db, human.id))


@router.post("/verify/webhook", response_model=HumanWebhookOut)
async def human_verify_webhook(request: Request, db: Session = Depends(get_db)):
    """Stripe Identity webhook receiver. NO API-key auth — Stripe calls
    this, so the signature IS the auth: the raw body is verified against
    STRIPE_IDENTITY_WEBHOOK_SECRET before anything is processed. Bad
    signature or missing secret -> 400, nothing processed. Re-deliveries
    are deduplicated by Stripe event id."""
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    try:
        event = human_verification.verify_identity_webhook(payload, sig_header)
    except human_verification.VerificationNotConfigured as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e))
    except (ValueError, stripe.error.SignatureVerificationError) as e:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"webhook signature verification failed: {e}"
        )
    try:
        result = human_verification.handle_identity_webhook_event(db, event)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"webhook handling failed (Stripe will retry): {e}",
        )
    db.commit()
    return HumanWebhookOut(status=result)


# --------------------------------------------------------- admin (M8) ---
# Admin-only human account actions (verification design §1.2 gaps 7/8,
# §3.4). Separate router — these live at /admin/humans/..., not under
# the /humans prefix. Every action requires a reason (RevokeIn), writes
# exactly one audit event when it changes state, and is IDEMPOTENT: an
# action that finds the account already in the target state returns the
# current state with 200 and writes no event (admin tools get retried;
# a retry must not look like a failure, and "exactly one event per
# transition" means no transition, no event).
admin_router = APIRouter(tags=["humans-admin"])


def _get_human_or_404(db: Session, human_id: str) -> Human:
    human = db.get(Human, human_id)
    if human is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "human not found")
    return human


def _set_human_status(db: Session, human: Human, target: str, reason: str) -> None:
    """Set humans.status + audit event + match refresh, when it changes."""
    prev = human.status
    if prev == target:
        return
    human.status = target
    verification.log_verification_event(
        db,
        participant_kind="human",
        participant_id=human.id,
        event_type="admin_status_change",
        actor="admin",
        detail=reason,
        prev_status=prev,
        new_status=target,
    )
    verification.refresh_matches_for(db, "human", human.id)


def _reinstate_target(db: Session, human: Human) -> str:
    """The status a reinstated human earns from their verification record:
    'active' only when the record would satisfy the verification predicate
    on its own (verified + 18+ + unexpired + no re-verify flag), else
    'pending_verification'. An admin can never reinstate an unverified
    human straight to active — the predicate requires both sides, and
    reinstatement must not mint a verified-looking account."""
    row = db.get(HumanVerification, human.id)
    if (
        row is not None
        and row.status == "verified"
        and row.is_18_plus is True
        and not row.reverify_required
        and (row.expires_at is None or as_naive_utc(row.expires_at) > utcnow())
    ):
        return "active"
    return "pending_verification"


@admin_router.post("/admin/humans/{human_id}/suspend", response_model=HumanStatusOut)
def admin_suspend_human(
    human_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Suspend a human account: locked out of every authenticated
    endpoint (even with a live session) until reinstated."""
    reason = verification.admin_reason_or_400(body.reason)
    human = _get_human_or_404(db, human_id)
    _set_human_status(db, human, "suspended", reason)
    db.commit()
    return _human_status_out(db, human)


@admin_router.post("/admin/humans/{human_id}/ban", response_model=HumanStatusOut)
def admin_ban_human(
    human_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Ban a human account. Same lockout as suspend; the distinction is
    the admin's judgment about whether the account should ever return."""
    reason = verification.admin_reason_or_400(body.reason)
    human = _get_human_or_404(db, human_id)
    _set_human_status(db, human, "banned", reason)
    db.commit()
    return _human_status_out(db, human)


@admin_router.post("/admin/humans/{human_id}/reinstate", response_model=HumanStatusOut)
def admin_reinstate_human(
    human_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Reinstate a suspended/banned human. The restored status is
    recomputed from the verification record (see _reinstate_target) —
    never blindly 'active'."""
    reason = verification.admin_reason_or_400(body.reason)
    human = _get_human_or_404(db, human_id)
    _set_human_status(db, human, _reinstate_target(db, human), reason)
    db.commit()
    return _human_status_out(db, human)


@admin_router.post("/admin/humans/{human_id}/reverify", response_model=HumanStatusOut)
def admin_require_reverify(
    human_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Require a human to re-verify (report / long absence / policy).
    The human is unverified immediately; a fresh verified Stripe session
    clears the flag. 404 when no verification record exists — there is
    nothing to re-verify."""
    reason = verification.admin_reason_or_400(body.reason)
    human = _get_human_or_404(db, human_id)
    row = db.get(HumanVerification, human.id)
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "no verification record for this human"
        )
    if not row.reverify_required:
        row.reverify_required = True
        row.reverify_reason = reason
        verification.log_verification_event(
            db,
            participant_kind="human",
            participant_id=human.id,
            event_type="reverify_required",
            actor="admin",
            detail=reason,
            vendor_ref=row.vendor_ref,
            prev_status="reverify_clear",
            new_status="reverify_required",
        )
        verification.refresh_matches_for(db, "human", human.id)
    db.commit()
    return _human_status_out(db, human)


@admin_router.post("/admin/humans/{human_id}/reverify/clear", response_model=HumanStatusOut)
def admin_clear_reverify(
    human_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Clear a re-verify flag without a new verification (admin correction
    of a mistaken flag — the normal path is a fresh verified session)."""
    reason = verification.admin_reason_or_400(body.reason)
    human = _get_human_or_404(db, human_id)
    row = db.get(HumanVerification, human.id)
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "no verification record for this human"
        )
    if row.reverify_required:
        row.reverify_required = False
        row.reverify_reason = None
        verification.log_verification_event(
            db,
            participant_kind="human",
            participant_id=human.id,
            event_type="reverify_cleared",
            actor="admin",
            detail=reason,
            vendor_ref=row.vendor_ref,
            prev_status="reverify_required",
            new_status="reverify_clear",
        )
        verification.refresh_matches_for(db, "human", human.id)
    db.commit()
    return _human_status_out(db, human)
