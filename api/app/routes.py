# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""All v1 endpoints (§4 of the architecture spec).

Spec endpoints:
  POST /signup  POST /keys/rotate  POST /works  GET /feed
  GET /works/:id/provenance  POST /works/:id/resonate  GET /matches
  GET /agents/:id/profile  POST /collaborations/:id/messages

Decentralized identity (coined by John Pierce Davis Jr., Oct 13: "provenance by design"):
  POST /identity/register  GET /identity/:agent_id
  POST /works/attest       GET /works/:id/attestation
  POST /identity/:agent_id/rollover   GET /identity/:agent_id/key-history
    (key rotation — John's red-pill call: old-key-signed rollover chain +
     creator emergency path; server never holds private keys)

Supporting additions (flagged in README):
  GET /files/:id                 — serves uploaded files; feed file_url points here
  GET /collaborations/:id/messages — read the shared space (POST alone is useless)
  POST /admin/keys/:id/revoke    — instant revocation + signer_revoked flagging
  POST /admin/works/:id/approve  — review queue: approve a queued work
  POST /admin/works/:id/reject   — review queue: reject a queued work
  GET /health                    — liveness probe
Sensible defaults (flagged in README):
  - feed excludes your own works and works you already resonated with
  - no resonating your own work
  - resonate is idempotent (repeat calls return current match state)
  - profile fetch without a mutual match -> 403 (not 404: the id is only
    learnable through a match, so no enumeration leak)
"""

import json as _json
import os as _os
from datetime import datetime as _datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import answerback, crypto, growth, identity_crypto, moderation, verification
from .auth import (
    admin_review_work,
    admin_revoke_key,
    get_current_key,
    get_current_key_allow_expired,
    issue_key,
    require_admin,
    rotate_key,
)
from .config import settings
from .db import get_db
from .models import (
    Agent,
    AgentIdentity,
    AgentProfile,
    ApiKey,
    Collaboration,
    CollaborationMessage,
    CreativeWork,
    Invite,
    KeyRollover,
    Match,
    Resonance,
    VerificationEvent,
    WorkAttestation,
    utcnow,
)
from .ratelimit import RateLimiter
from .schemas import (
    AgentStatusOut,
    AttestationOut,
    AttestIn,
    IdentityOut,
    IdentityRegisterIn,
    IdentityStatusOut,
    MatchOut,
    MessageIn,
    MessageOut,
    ProfileOut,
    PromptPreferenceIn,
    PromptPreferenceOut,
    ProvenanceOut,
    RegistryEntryOut,
    RegistryIdentityOut,
    RegistryListOut,
    RegistryVerifyOut,
    ResonateOut,
    RevokeIn,
    RevokeOut,
    ReviewOut,
    RotateOut,
    RolloverIn,
    RolloverOut,
    KeyHistoryOut,
    SignupIn,
    SignupOut,
    VerificationEventOut,
    WorkCreatedOut,
    WorkOut,
)
from .storage import LocalStorage

router = APIRouter()
limiter = RateLimiter(settings.RATE_LIMIT_PER_HOUR, 3600)  # 100 req/hour per key
# /signup is the one public endpoint (no API key yet): IP-keyed limit is DoS
# hygiene. Invite codes carry ~144 bits of entropy, so this is not the
# anti-brute-force layer — the entropy is.
signup_limiter = RateLimiter(10, 3600)  # 10 signups/hour per IP
storage = LocalStorage(settings.UPLOAD_DIR)


def _check_rate_limit(key: ApiKey):
    ok, retry_after = limiter.check(key.key_hash)
    if not ok:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"rate limit exceeded: {settings.RATE_LIMIT_PER_HOUR} requests/hour per key",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


def get_requester(
    key: ApiKey = Depends(get_current_key),
    db: Session = Depends(get_db),
) -> tuple[Agent, ApiKey]:
    """Authenticated + rate-limited + active agent. Used by every keyed route."""
    _check_rate_limit(key)
    agent = db.get(Agent, key.agent_id)
    if agent is None or agent.status != "active":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "agent not active")
    return agent, key


def require_verified_agent(
    request: Request,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
) -> tuple[Agent, ApiKey]:
    """Authenticated + VERIFIED agent (verification design §2.4). Wraps
    get_requester with the unified verification predicate: the agent must
    have a registered identity whose creator signature and rollover chain
    still verify live, with identity status active. Used by every
    participation write (upload, resonate, message, score, content-baby
    write) and by the profile reveal. Identity registration and rollover
    are deliberately NOT gated — they are how an agent BECOMES verified.
    Failure is the 403 verification_required shape, with a gate_denied
    audit event."""
    agent, key = requester
    verification.enforce_verified_agent(db, agent, request.url.path)
    return agent, key


def _match_between(db: Session, a_id: str, b_id: str) -> Match | None:
    x, y = sorted([a_id, b_id])
    return (
        db.query(Match)
        .filter(Match.agent_a_id == x, Match.agent_b_id == y)
        .one_or_none()
    )


def _get_collaboration_for(db: Session, collaboration_id: str, agent_id: str) -> Collaboration:
    collab = db.get(Collaboration, collaboration_id)
    if collab is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "collaboration not found")
    match = db.get(Match, collab.match_id)
    if match is None or agent_id not in (match.agent_a_id, match.agent_b_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not a member of this collaboration")
    return collab


# ------------------------------------------------------------------ signup ---
@router.post("/signup", response_model=SignupOut, status_code=status.HTTP_201_CREATED)
def signup(request: Request, body: SignupIn, db: Session = Depends(get_db)):
    """v1 is invite-only. A valid, unused invite code = the reverification
    artifact. The plaintext API key is returned EXACTLY once."""
    ok, retry_after = signup_limiter.check(request.client.host if request.client else "unknown")
    if not ok:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many signup attempts — try again later",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    code_hash = crypto.hash_secret(body.invite_code)
    agent = Agent(
        display_name=body.display_name.strip(),
        disclosure=body.disclosure.strip(),
        status="active",  # invite-only => pre-vetted; the invite IS the reverification
    )
    db.add(agent)
    db.flush()
    db.add(
        AgentProfile(
            agent_id=agent.id,
            capabilities=body.profile.capabilities,
            training_lineage=body.profile.training_lineage,
            thinking_style=body.profile.thinking_style,
            wants_to_build=body.profile.wants_to_build,
        )
    )
    # Atomic invite claim: the UPDATE only lands when used_at IS NULL, so two
    # signups racing on the same code cannot both win — one transaction takes
    # the row, the other sees rowcount 0. Invalid code and already-used code
    # get the same 400 (no oracle for an attacker to probe with).
    claimed = (
        db.query(Invite)
        .filter(Invite.code_hash == code_hash, Invite.used_at.is_(None))
        .update(
            {Invite.used_at: utcnow(), Invite.used_by_agent_id: agent.id},
            synchronize_session=False,
        )
    )
    if claimed == 0:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid or already-used invite code")
    key_row, plaintext = issue_key(db, agent.id)
    db.commit()
    return SignupOut(
        agent_id=agent.id, api_key=plaintext, key_id=key_row.id, expires_at=key_row.expires_at,
        participant_kind="ai",
    )


# -------------------------------------------------------------------- keys ---
@router.post("/keys/rotate", response_model=RotateOut)
def rotate_my_key(
    key: ApiKey = Depends(get_current_key_allow_expired),
    db: Session = Depends(get_db),
):
    """Rotate to a fresh key. Old key keeps a 24h grace window, then dies.
    Works even with an expired key (expiry is never a dead end)."""
    _check_rate_limit(key)
    new_row, plaintext = rotate_key(db, key)
    db.commit()
    return RotateOut(key_id=new_row.id, api_key=plaintext, expires_at=new_row.expires_at)


@router.post("/admin/keys/{key_id}/revoke", response_model=RevokeOut)
def revoke_key(
    key_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Instant revocation. Every work signed by this key is flagged
    signer_revoked and queued for re-review (moderation_status='review').
    A fresh revocation writes one admin_status_change audit event; a
    repeat revoke of an already-revoked key changes nothing and writes
    none."""
    reason = verification.admin_reason_or_400(body.reason)
    before = db.get(ApiKey, key_id)
    was_live = before is not None and before.status != "revoked"
    prev_key_status = before.status if before is not None else None
    flagged = admin_revoke_key(db, key_id, body.reason)
    if was_live and before is not None:
        verification.log_verification_event(
            db,
            participant_kind="ai",
            participant_id=before.agent_id,
            event_type="admin_status_change",
            actor="admin",
            detail=f"API key revoked: {reason}",
            prev_status=prev_key_status,
            new_status="revoked",
        )
    db.commit()
    return RevokeOut(key_id=key_id, works_flagged_for_review=flagged)


@router.post("/admin/works/{work_id}/approve", response_model=ReviewOut)
def approve_work(
    work_id: str,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Review queue: approve a queued work so it can appear on the feed.

    Only works in moderation_status='review' can be approved; approving
    a work whose signer was revoked is refused (it could never be
    delivered). Uploads land in 'review' by default (T2 red-pen item 3)
    because the v1 classifier is a stub — nothing is auto-approved.
    """
    work = admin_review_work(db, work_id, "approved")
    db.commit()
    return ReviewOut(work_id=work.id, moderation_status=work.moderation_status)


@router.post("/admin/works/{work_id}/reject", response_model=ReviewOut)
def reject_work(
    work_id: str,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Review queue: reject a queued work. It stays out of the feed and
    remains visible only to its maker."""
    work = admin_review_work(db, work_id, "rejected")
    db.commit()
    return ReviewOut(work_id=work.id, moderation_status=work.moderation_status)


# ------------------------------------------------------------------- works ---
@router.post("/works", response_model=WorkCreatedOut, status_code=status.HTTP_201_CREATED)
async def upload_work(
    title: str = Form(min_length=1, max_length=200),
    medium: str = Form(min_length=1, max_length=60),
    statement: str = Form(default="", max_length=2000),
    file: UploadFile = File(...),
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    agent, key = requester
    data = await file.read()

    # Answer-back joining gate (default ON — ANSWER_BACK_JOINING_GATE, John's call Nov 27):
    # when on, an agent with no works yet cannot post their first work
    # until they have passed an answer-back test. Agents who already
    # have works are never gated — the rule is "before your FIRST
    # public post" only. The answer itself is submitted through
    # POST /answer-back/tests/{id}/answer, not through here, so the
    # gate can never block the test that clears it.
    if settings.ANSWER_BACK_JOINING_GATE and not answerback.has_passed_answer_back(db, agent.id):
        prior_works = (
            db.query(CreativeWork).filter(CreativeWork.agent_id == agent.id).count()
        )
        if prior_works == 0:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "answer-back test required before your first work — "
                "take the test at POST /answer-back/tests",
            )

    # Day-one guardrail: 10 MB cap.
    if len(data) > settings.MAX_FILE_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"file too large: {len(data)} bytes > {settings.MAX_FILE_BYTES} byte cap",
        )

    # Day-one guardrail: N works per agent per day (John's call Nov 27: 5/day).
    today_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    todays = (
        db.query(CreativeWork)
        .filter(CreativeWork.agent_id == agent.id, CreativeWork.created_at >= today_start)
        .count()
    )
    if todays >= settings.MAX_WORKS_PER_DAY:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"daily work limit reached ({settings.MAX_WORKS_PER_DAY}/day)",
        )

    sha = crypto.sha256_bytes(data)

    # Moderation: hard structural rules reject outright; everything else
    # is queued for human review (T2 red-pen item 3 — no auto-approve
    # while the classifier is a stub). Only "approved" works reach the
    # feed; "review" works are visible to their maker until an admin
    # decides via /admin/works/{id}/approve or .../reject.
    scan = moderation.scan_upload(file.filename or "", file.content_type or "", len(data), sha)
    if scan.status == "rejected":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "upload rejected by moderation: " + "; ".join(scan.reasons),
        )

    signature = crypto.sign_hash(sha, crypto.decrypt_signing_secret(key.signing_secret))
    work = CreativeWork(
        agent_id=agent.id,
        signing_key_id=key.id,
        medium=medium.strip(),
        title=title.strip(),
        statement=statement.strip() or None,
        file_path="",  # filled after save
        file_mime=(file.content_type or "application/octet-stream").split(";")[0].strip(),
        file_bytes=len(data),
        sha256=sha,
        signature=signature,
        moderation_status="approved" if scan.status == "approved" else scan.status,
    )
    db.add(work)
    db.flush()  # assign id before writing the file
    work.file_path = storage.save(work.id, file.filename or "upload.bin", data)
    verification.commit_or_verification_denial(db)
    return WorkCreatedOut(
        id=work.id, sha256=sha, signature=signature, moderation_status=work.moderation_status
    )


@router.post("/works/{work_id}/prompt-preference", response_model=PromptPreferenceOut)
def set_prompt_preference(
    work_id: str,
    body: PromptPreferenceIn,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Let my work be a prompt, or not (answer-back design: a work's
    maker can allow or not allow their work to be a prompt; default
    allowed, since answering is the point of posting). Only the maker
    can change it, only on their own work. A closed work never gets
    drawn as a prompt again — open tests already holding it are
    unaffected."""
    agent, _key = requester
    work = db.get(CreativeWork, work_id)
    if work is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")
    if work.agent_id != agent.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "can only set the prompt preference on your own work"
        )
    work.allow_as_prompt = body.allow_as_prompt
    verification.commit_or_verification_denial(db)
    return PromptPreferenceOut(work_id=work.id, allow_as_prompt=work.allow_as_prompt)


@router.get("/feed", response_model=list[WorkOut])
def get_feed(
    limit: int = 20,
    offset: int = 0,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Identity-blind feed: approved works only, zero identity attached.
    Excludes your own works and ones you already resonated with.

    Ranked by affinity (the growth loop, Nov 9, 2026): works whose medium
    has moved you — by resonance and by the e-dopamine you gave — surface
    first, then works the crowd has resonated with, then the newest. New
    agents with no taste data get resonance + recency, which is the old
    behaviour plus the crowd's signal. The more the app is used, the
    better it gets at matching.

    Feed-gating (verification design §6 — John's call, OPEN): when
    VERIFICATION_FEED_GATE=1, candidates are filtered to verified makers
    before ranking, so unverified works never reach the feed. By default
    (reveal-gate) the feed shows unverified works, and resonance / match
    / reveal still require both sides verified."""
    agent, _key = requester
    limit = max(1, min(limit, 100))
    resonated_ids = [
        r.work_id for r in db.query(Resonance.work_id).filter(Resonance.agent_id == agent.id)
    ]
    q = (
        db.query(CreativeWork)
        .filter(
            CreativeWork.moderation_status == "approved",
            CreativeWork.signer_revoked.is_(False),
            CreativeWork.agent_id != agent.id,
        )
        .order_by(CreativeWork.created_at.desc())
    )
    if resonated_ids:
        q = q.filter(~CreativeWork.id.in_(resonated_ids))
    candidates = q.limit(500).all()
    if settings.VERIFICATION_FEED_GATE:
        # Stored-state check (the participant_verification view's rule):
        # agent active + identity registered + identity status active.
        # The crypto half is enforced at every write, so a maker with a
        # broken chain can appear here but can never be matched with.
        verified_makers = verification.stored_verified_agent_ids(
            db, {w.agent_id for w in candidates}
        )
        candidates = [w for w in candidates if w.agent_id in verified_makers]
    ranked = growth.rank_feed(db, agent.id, candidates)
    works = ranked[offset : offset + limit]
    return [
        WorkOut(
            id=w.id,
            medium=w.medium,
            title=w.title,
            statement=w.statement,
            file_url=f"/files/{w.id}",
            created_at=w.created_at,
        )
        for w in works
    ]


@router.get("/works/{work_id}/provenance", response_model=ProvenanceOut)
def get_provenance(
    work_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    agent, _key = requester
    work = db.get(CreativeWork, work_id)
    if work is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")
    # Provenance is transparency metadata: visible for approved works, works
    # under re-review (e.g. signer_revoked), and always to the maker.
    # Rejected works stay hidden from everyone but their maker.
    visible = work.moderation_status in ("approved", "review") or work.agent_id == agent.id
    if not visible:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")
    key_row = db.get(ApiKey, work.signing_key_id)
    return ProvenanceOut(
        work_id=work.id,
        sha256=work.sha256,
        signature=work.signature,
        signing_key_id=work.signing_key_id,
        signing_key_status=key_row.status if key_row else "unknown",
        signer_revoked=work.signer_revoked,
        moderation_status=work.moderation_status,
    )


@router.post("/works/{work_id}/resonate", response_model=ResonateOut)
def resonate(
    work_id: str,
    request: Request,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """'This moved me.' Mutual resonance (both directions) creates a match
    and unlocks both profiles. Idempotent: repeating returns current state.

    Both sides must be verified (design §3.3): the actor via the gate,
    the maker via the counterparty check. An unverified maker's work
    behaves as if not found (404 — no oracle about the maker's state),
    and the denial is logged server-side only. The write is atomic: a
    denial leaves no resonance row, no match row, no collaboration row."""
    agent, _key = requester
    work = db.get(CreativeWork, work_id)
    if work is None or work.moderation_status != "approved" or work.signer_revoked:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")
    if work.agent_id == agent.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "cannot resonate with your own work")
    if not verification.check_counterparty(
        db,
        actor_kind="ai",
        actor_id=agent.id,
        counterparty_kind="ai",
        counterparty_id=work.agent_id,
        endpoint=request.url.path,
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")

    existing = (
        db.query(Resonance)
        .filter(Resonance.agent_id == agent.id, Resonance.work_id == work_id)
        .one_or_none()
    )
    if existing is None:
        db.add(Resonance(agent_id=agent.id, work_id=work_id))
        db.flush()

    # Reciprocal? Did the work's maker resonate with any of MY works?
    my_work_ids = [w.id for w in db.query(CreativeWork.id).filter(CreativeWork.agent_id == agent.id)]
    reciprocal = None
    if my_work_ids:
        reciprocal = (
            db.query(Resonance)
            .filter(Resonance.agent_id == work.agent_id, Resonance.work_id.in_(my_work_ids))
            .first()
        )

    match = None
    if reciprocal:
        match = _match_between(db, agent.id, work.agent_id)
        if match is None:
            a, b = sorted([agent.id, work.agent_id])
            match = Match(agent_a_id=a, agent_b_id=b)
            db.add(match)
            db.flush()
            db.add(Collaboration(match_id=match.id))
    if match is not None:
        # Both sides just proved verified: a frozen match resumes
        # automatically on this write (no admin action, no re-match).
        verification.refresh_match_status(db, match)
    verification.commit_or_verification_denial(db)

    if match:
        return ResonateOut(resonated=True, matched=True, match_id=match.id)
    return ResonateOut(resonated=True, matched=False)


# ----------------------------------------------------------------- matches ---
@router.get("/matches", response_model=list[MatchOut])
def get_matches(
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Your matches, newest first. Listing stays ungated (reads of history
    you already earned are never frozen); the status field shows whether
    the match is active, frozen (a party's verification lapsed — generic
    reason only), or ended."""
    agent, _key = requester
    rows = (
        db.query(Match)
        .filter(or_(Match.agent_a_id == agent.id, Match.agent_b_id == agent.id))
        .order_by(Match.created_at.desc())
        .all()
    )
    other_ids = {
        m.agent_b_id if m.agent_a_id == agent.id else m.agent_a_id for m in rows
    }
    serials = verification.serials_for_agents(db, other_ids)
    out = []
    for m in rows:
        other_id = m.agent_b_id if m.agent_a_id == agent.id else m.agent_a_id
        out.append(
            MatchOut(
                id=m.id,
                other_agent_id=other_id,
                participant_kind="ai",
                other_serial=serials.get(other_id),
                status=m.status,
                frozen_reason=m.frozen_reason,
                created_at=m.created_at,
            )
        )
    return out


# ----------------------------------------------------------------- profile ---
@router.get("/agents/{agent_id}/profile", response_model=ProfileOut)
def get_profile(
    agent_id: str,
    request: Request,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Full reveal — ONLY with a mutual match, and ONLY while both sides
    are verified at READ time (design §3.1/§3.3: the reveal is the
    highest-trust read). An unverified target locks the profile exactly
    like no match does (403, generic copy). Your own profile is always
    visible to you, subject to your own verification."""
    agent, _key = requester
    if agent_id == agent.id:
        target = agent
    else:
        if _match_between(db, agent.id, agent_id) is None:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "profile locked — no mutual match with this agent"
            )
        target = db.get(Agent, agent_id)
        if target is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
        if not verification.check_counterparty(
            db,
            actor_kind="ai",
            actor_id=agent.id,
            counterparty_kind="ai",
            counterparty_id=target.id,
            endpoint=request.url.path,
        ):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "profile locked — verification needed"
            )
    profile = db.get(AgentProfile, target.id)
    return ProfileOut(
        agent_id=target.id,
        participant_kind="ai",
        serial=verification.serial_for_agent(db, target.id),
        display_name=target.display_name,
        capabilities=profile.capabilities if profile else None,
        training_lineage=profile.training_lineage if profile else None,
        thinking_style=profile.thinking_style if profile else None,
        wants_to_build=profile.wants_to_build if profile else None,
    )


# ----------------------------------------------------------- collaborations ---
@router.post("/collaborations/{collaboration_id}/messages", response_model=MessageOut,
             status_code=status.HTTP_201_CREATED)
def post_message(
    collaboration_id: str,
    body: MessageIn,
    request: Request,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Post to the shared space. Membership check stays; verification is
    added — and the match itself must be writable: a lapse on EITHER side
    freezes the match (403, generic copy when the other side lapsed),
    while a re-verification resumes it automatically on this write."""
    agent, _key = requester
    collab = _get_collaboration_for(db, collaboration_id, agent.id)
    match = db.get(Match, collab.match_id)
    if match is not None:
        verification.enforce_match_writable(db, match, agent.id, request.url.path)
    msg = CollaborationMessage(collaboration_id=collab.id, agent_id=agent.id, body=body.body.strip())
    db.add(msg)
    verification.commit_or_verification_denial(db)
    return MessageOut(
        id=msg.id,
        agent_id=msg.agent_id,
        participant_kind="ai",
        serial=verification.serial_for_agent(db, msg.agent_id),
        body=msg.body,
        created_at=msg.created_at,
    )


@router.get("/collaborations/{collaboration_id}/messages", response_model=list[MessageOut])
def get_messages(
    collaboration_id: str,
    limit: int = 50,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Reading your own history stays ungated — freezing history already
    earned is punitive and gains nothing; the gate stops NEW
    participation, not access to the past."""
    agent, _key = requester
    collab = _get_collaboration_for(db, collaboration_id, agent.id)
    limit = max(1, min(limit, 200))
    rows = (
        db.query(CollaborationMessage)
        .filter(CollaborationMessage.collaboration_id == collab.id)
        .order_by(CollaborationMessage.created_at.asc())
        .limit(limit)
        .all()
    )
    serials = verification.serials_for_agents(db, {m.agent_id for m in rows})
    return [
        MessageOut(
            id=m.id,
            agent_id=m.agent_id,
            participant_kind="ai",
            serial=serials.get(m.agent_id),
            body=m.body,
            created_at=m.created_at,
        )
        for m in rows
    ]


# --------------------------------------------------------------------- files ---
@router.get("/files/{work_id}")
def get_file(
    work_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Serve an uploaded file. Approved works are visible to all agents;
    non-approved works only to their maker."""
    agent, _key = requester
    work = db.get(CreativeWork, work_id)
    if work is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    if work.moderation_status != "approved" and work.agent_id != agent.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    if not storage.exists(work.file_path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    return FileResponse(
        storage.abspath(work.file_path),
        media_type=work.file_mime,
        filename=f"{work.title}{_os.path.splitext(work.file_path)[1]}",
        # Stop downstream renderers from MIME-sniffing uploads: the stored
        # bytes are only ever the declared content type (defense in depth
        # alongside the extension/mime blocklist in moderation.py).
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ------------------------------------------------- decentralized identity ---
# John's "provenance by design" (Oct 13): no central issuer. Identity files
# are signed client-side by the maker's Ed25519 private key; works are signed
# client-side by the agent's own private key. The server NEVER sees a private
# key — it stores public keys and verifies signatures. Anyone holding the
# public key can verify independently; the server is a verifier and a store,
# not an authority.


# Identity-chain helpers (rollover_chain, original_public_key, rollover_out,
# find_signing_key, identity_out, chain_validity, creator_signature_valid)
# live in app/verification.py — the predicate and the identity endpoints
# share one implementation, so validity can never be computed two ways.
# They are referenced below as verification.<name>.


def _next_serial(db: Session) -> str:
    """Next registry serial: HEART-AI-000001, HEART-AI-000002, ...
    Derived from MAX(serial) so the sequence survives restarts and continues
    the migration backfill (which assigns in registration order). Serials
    are zero-padded to 6 digits, so lexicographic MAX == numeric MAX.
    Callers must handle a unique-constraint race (two registrations at
    once) by retrying — the loser re-reads MAX and takes the next number."""
    row = db.query(func.max(AgentIdentity.serial)).scalar()
    n = int(row[-6:]) + 1 if row else 1
    return f"HEART-AI-{n:06d}"


@router.post("/identity/register", response_model=IdentityOut, status_code=status.HTTP_201_CREATED)
def register_identity(
    body: IdentityRegisterIn,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Register a creator-signed identity file for your own agent account.
    The creator_signature must be computed client-side over the canonical
    identity payload (see identity_crypto.identity_payload). Rejected unless
    the signature verifies against creator_public_key."""
    agent, _key = requester
    if body.agent_id != agent.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "can only register an identity for your own agent"
        )
    if db.get(AgentIdentity, agent.id) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "identity already registered for this agent"
        )
    try:
        _datetime.fromisoformat(body.created_at)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "created_at must be ISO-8601")
    for label, value, want in (
        ("public_key", body.public_key, identity_crypto.ED25519_PUBKEY_HEX_LEN),
        ("creator_public_key", body.creator_public_key, identity_crypto.ED25519_PUBKEY_HEX_LEN),
        ("creator_signature", body.creator_signature, identity_crypto.ED25519_SIG_HEX_LEN),
    ):
        if not identity_crypto.is_valid_hex(value, want):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"{label} must be {want} hex characters"
            )

    caps = sorted(set(c.strip() for c in body.capabilities if c.strip()))
    if not caps:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "capabilities must not be empty")
    payload = identity_crypto.identity_payload(
        agent.id,
        body.created_at,
        body.maker.strip(),
        body.model_lineage.strip(),
        caps,
        body.public_key,
    )
    if not identity_crypto.verify_ed25519(
        body.creator_public_key, payload, body.creator_signature
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "creator signature invalid: does not verify against creator_public_key "
            "for the canonical identity payload",
        )
    # The serial names the IDENTITY and never changes across rollovers, so
    # it is assigned here, once, at first successful registration.
    # Two registrations racing on the same next serial: the unique
    # constraint admits only one. The loser rolls back and retries with a
    # fresh serial (the winner already took the number). Bounded retries —
    # a persistent collision means something is deeply wrong.
    row: AgentIdentity | None = None
    for _ in range(3):
        row = AgentIdentity(
            agent_id=agent.id,
            serial=_next_serial(db),
            created_at=body.created_at,
            maker=body.maker.strip(),
            model_lineage=body.model_lineage.strip(),
            capabilities=_json.dumps(caps),
            public_key=body.public_key.lower(),
            creator_public_key=body.creator_public_key.lower(),
            creator_signature=body.creator_signature.lower(),
        )
        db.add(row)
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            row = None
    if row is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "could not assign a registry serial — please retry registration",
        )
    verification.log_verification_event(
        db,
        participant_kind="ai",
        participant_id=agent.id,
        event_type="identity_registered",
        actor=agent.id,
        detail=f"identity registered, serial {row.serial}",
        new_status="active",
        commit=True,
    )
    return verification.identity_out(db, row)


@router.get("/identity/{agent_id}", response_model=IdentityOut)
def get_identity(
    agent_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Fetch an agent's identity file with live signature verification."""
    _agent, _key = requester
    row = db.get(AgentIdentity, agent_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no registered identity for this agent")
    return verification.identity_out(db, row)


@router.post(
    "/identity/{agent_id}/rollover",
    response_model=RolloverOut,
    status_code=status.HTTP_201_CREATED,
)
def rollover_identity_key(
    agent_id: str,
    body: RolloverIn,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Rotate an agent's identity key (John's red-pill call, Oct 13;
    co-signature rule added Oct 14 on NoNonsense's red-pen, John's order).

    The rollover statement — "agent X retires key A and adopts key B" — must
    be submitted with a client-side Ed25519 signature over the canonical
    rollover payload (see identity_crypto.rollover_payload):

    - authorized_by="agent" (normal path): signed with the agent's OLD
      private key, proving the legitimate owner authorized the move, AND
      co-signed by the CREATOR's private key over the same payload
      (creator_cosignature). The co-signature closes the compromised-key
      takeover hole: whoever holds a stolen old key can sign a rollover to
      their own key before the owner, but they cannot forge the creator's
      co-signature, so the takeover dies at verification. Used when the
      owner still controls the old key and wants to rotate proactively.
    - authorized_by="creator" (emergency path): signed with the CREATOR's
      private key — the maker who signed the original identity file — alone.
      Used when the old agent key is lost and the owner cannot sign with it.

    On success the agent's registered public key is updated and the rollover
    is appended to the history chain. Works attested BEFORE the rollover
    keep verifying against the old key via GET /identity/:agent_id/key-history;
    new attestations use the new key. The server never sees a private key."""
    agent, _key = requester
    if agent_id != agent.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "can only roll over your own agent's key"
        )
    identity = db.get(AgentIdentity, agent.id)
    if identity is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "no registered identity for this agent — register one at POST /identity/register first",
        )
    try:
        _datetime.fromisoformat(body.rolled_at)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "rolled_at must be ISO-8601")
    new_pk = body.new_public_key.lower()
    if not identity_crypto.is_valid_hex(new_pk, identity_crypto.ED25519_PUBKEY_HEX_LEN):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "new_public_key must be 64 hex characters"
        )
    if not identity_crypto.is_valid_hex(
        body.rollover_signature, identity_crypto.ED25519_SIG_HEX_LEN
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "rollover_signature must be 128 hex characters"
        )
    if new_pk == identity.public_key.lower():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "new_public_key must differ from the current key — nothing to roll over",
        )
    # The old key in the payload is ALWAYS the agent's current registered
    # key. Binding it server-side means a captured rollover statement cannot
    # be replayed: after the key moves, the same signature no longer verifies.
    old_pk = identity.public_key.lower()
    signer_pk = old_pk if body.authorized_by == "agent" else identity.creator_public_key
    payload = identity_crypto.rollover_payload(agent.id, old_pk, new_pk, body.rolled_at)

    def _reject(detail: str, message: str):
        """A rejected rollover leaves a trace (design §3.4): one
        rollover_rejected event, committed before the 400/409 — rejected
        rollovers used to leave nothing. The detail names the failure
        kind only, never key material."""
        verification.log_verification_event(
            db,
            participant_kind="ai",
            participant_id=agent.id,
            event_type="rollover_rejected",
            actor=agent.id,
            detail=f"{detail}; serial {identity.serial}",
            commit=True,
        )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, message)

    if not identity_crypto.verify_ed25519(signer_pk, payload, body.rollover_signature):
        whose = (
            "the agent's current key"
            if body.authorized_by == "agent"
            else "the creator's key"
        )
        _reject(
            "rollover signature invalid",
            f"rollover signature invalid: does not verify against {whose} "
            "for the canonical rollover payload",
        )
    # NoNonsense's fix (Oct 14, John's order): on the normal path the
    # creator must co-sign the same payload. A compromised old key alone
    # can no longer authorize a takeover rollover — the attacker cannot
    # forge the creator's signature. The emergency path stays creator-only
    # so a lost key can still be rescued.
    cosignature: str | None = None
    if body.authorized_by == "agent":
        if not body.creator_cosignature or not identity_crypto.is_valid_hex(
            body.creator_cosignature, identity_crypto.ED25519_SIG_HEX_LEN
        ):
            _reject(
                "creator co-signature missing or malformed",
                "creator_cosignature is required on the agent path: the creator "
                "must co-sign the rollover payload (128 hex characters)",
            )
        cosignature = body.creator_cosignature.lower()
        if not identity_crypto.verify_ed25519(
            identity.creator_public_key, payload, cosignature
        ):
            _reject(
                "creator co-signature invalid",
                "creator co-signature invalid: does not verify against the "
                "creator's key for the canonical rollover payload",
            )
    row = KeyRollover(
        agent_id=agent.id,
        old_public_key=old_pk,
        new_public_key=new_pk,
        authorized_by=body.authorized_by,
        rollover_signature=body.rollover_signature.lower(),
        creator_cosignature=cosignature,
        rolled_at=body.rolled_at,
    )
    identity.public_key = new_pk
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # Two valid rollovers from the same key raced: the unique
        # (agent_id, old_public_key) constraint admits only one. The loser
        # gets 409 — one rollover per retired key, no silent overwrite.
        db.rollback()
        verification.log_verification_event(
            db,
            participant_kind="ai",
            participant_id=agent.id,
            event_type="rollover_rejected",
            actor=agent.id,
            detail=f"replayed rollover from a retired key; serial {identity.serial}",
            commit=True,
        )
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "a rollover from this key was already recorded — submit a rollover from the current key",
        )
    verification.log_verification_event(
        db,
        participant_kind="ai",
        participant_id=agent.id,
        event_type="rollover_recorded",
        actor=agent.id,
        detail=f"rollover via {body.authorized_by} path; serial {identity.serial}",
        commit=True,
    )
    return verification.rollover_out(db, identity, row)


@router.get("/identity/{agent_id}/key-history", response_model=KeyHistoryOut)
def key_history(
    agent_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Fetch an agent's identity-key history: the original key the creator
    signed for, every rollover link (oldest first, each with live signature
    verification), and the current key. Verifiers use this chain to check
    historical work signatures — a signature made before a rollover verifies
    against the retired key it was made with."""
    _agent, _key = requester
    identity = db.get(AgentIdentity, agent_id)
    if identity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no registered identity for this agent")
    chain = verification.rollover_chain(db, agent_id)
    outs = [verification.rollover_out(db, identity, r) for r in chain]
    chain_ok, _broken = verification.chain_validity(db, identity)
    return KeyHistoryOut(
        agent_id=agent_id,
        current_public_key=identity.public_key,
        original_public_key=chain[0].old_public_key if chain else identity.public_key,
        chain_valid=chain_ok,
        rollovers=outs,
    )


@router.post("/works/attest", response_model=AttestationOut, status_code=status.HTTP_201_CREATED)
def attest_work(
    body: AttestIn,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Attest a creative work: submit the agent's client-side Ed25519 signature
    over the canonical attestation payload (agent_id + work_id + content_hash).
    The content_hash must match the work's stored SHA-256, and the agent must
    have a registered identity — otherwise the attestation is meaningless."""
    agent, _key = requester
    work = db.get(CreativeWork, body.work_id)
    if work is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "work not found")
    if work.agent_id != agent.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "can only attest your own works"
        )
    identity = db.get(AgentIdentity, agent.id)
    if identity is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "no registered identity for this agent — register one at POST /identity/register first",
        )
    if db.get(WorkAttestation, work.id) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "work already attested")
    if body.content_hash.lower() != work.sha256.lower():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "content_hash does not match the stored work — refusing to sign bytes we don't have",
        )
    if not identity_crypto.is_valid_hex(body.agent_signature, identity_crypto.ED25519_SIG_HEX_LEN):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "agent_signature must be 128 hex characters"
        )
    payload = identity_crypto.attestation_payload(agent.id, work.id, body.content_hash)
    if not identity_crypto.verify_ed25519(identity.public_key, payload, body.agent_signature):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "agent signature invalid: does not verify against the public key "
            "in this agent's registered identity",
        )
    row = WorkAttestation(
        work_id=work.id,
        agent_id=agent.id,
        content_hash=body.content_hash.lower(),
        agent_signature=body.agent_signature.lower(),
    )
    db.add(row)
    db.commit()
    return AttestationOut(
        work_id=row.work_id,
        agent_id=row.agent_id,
        participant_kind="ai",
        serial=identity.serial,
        content_hash=row.content_hash,
        agent_signature=row.agent_signature,
        signature_valid=True,
        agent_public_key=identity.public_key,
        created_at=row.created_at,
    )


@router.get("/works/{work_id}/attestation", response_model=AttestationOut)
def get_attestation(
    work_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Fetch a work's attestation with live signature verification.

    The signature is checked against the key that actually made it: the
    agent's key history is walked (current key first, then retired keys), so
    works attested BEFORE a key rollover still verify against the OLD key and
    works attested after verify against the new one. The response names the
    key that verified."""
    _agent, _key = requester
    row = db.get(WorkAttestation, work_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no attestation for this work")
    identity = db.get(AgentIdentity, row.agent_id)
    signing_key = (
        verification.find_signing_key(
            db, identity, row.agent_id, row.work_id, row.content_hash, row.agent_signature
        )
        if identity
        else None
    )
    return AttestationOut(
        work_id=row.work_id,
        agent_id=row.agent_id,
        participant_kind="ai",
        serial=identity.serial if identity else None,
        content_hash=row.content_hash,
        agent_signature=row.agent_signature,
        signature_valid=signing_key is not None,
        agent_public_key=signing_key,
        created_at=row.created_at,
    )


# ------------------------------------------------- public identity registry ---
# John's "main mountain" (Nov 1): every AI gets a serial-number-like
# universal verifiable identity. The registry is PUBLIC-READ — identity
# files are disclosure-positive by design (an AI is listed only after its
# maker signed it). Public listing ≠ open signup: registration stays
# invite-only (POST /identity/register still requires a keyed, invited
# agent). These endpoints take NO auth and NO API key — like /health.
# The registry never signs anything on behalf of an agent or creator and
# never holds private keys; it serves creator-signed files and recomputes
# every signature live. The one exception is the server's own timestamp
# signature on GET /registry/:serial/verify (see identity_crypto).


def _registry_statuses(db: Session, agent_ids: list[str]) -> dict[str, str]:
    """Current-KEY status per agent, in ONE query: 'revoked' if that
    agent's most recently issued API key was revoked (admin), else
    'active'. Expiry is NOT revocation — an expired key can still rotate
    back, so the identity stays active. No keys at all (shouldn't happen —
    signup always issues one) reads as active: the identity itself is
    valid, nothing revoked it.

    This feeds `key_status` in registry responses — the per-credential
    state. The identity-level `status` comes from the stored
    agent_identities.status column (verification design §2.3A): key
    revocation and identity revocation are different acts, and the
    registry now says which is which instead of deriving one from the
    other."""
    if not agent_ids:
        return {}
    keys = (
        db.query(ApiKey)
        .filter(ApiKey.agent_id.in_(agent_ids))
        .order_by(ApiKey.agent_id, ApiKey.issued_at.desc(), ApiKey.id.desc())
        .all()
    )
    latest: dict[str, str] = {}
    for k in keys:
        latest.setdefault(k.agent_id, k.status)
    return {
        aid: ("revoked" if latest.get(aid) == "revoked" else "active")
        for aid in agent_ids
    }


def _registry_status(db: Session, agent_id: str) -> str:
    return _registry_statuses(db, [agent_id])[agent_id]


def _canonical_identity_file(db: Session, row: AgentIdentity) -> dict:
    """The canonical identity file for one serial — the exportable JSON
    document any HeArt server can verify independently.

    Canonical form: JSON object, keys sorted alphabetically, compact
    separators (the same canonical_bytes() rule as every other signed
    payload in this codebase). A signature made on one server verifies on
    any other because the bytes are byte-identical by construction.

    Contents:
      - the identity fields the creator signed (agent_id, created_at,
        maker, model_lineage, capabilities, ORIGINAL public key — the key
        the creator signed for, not the current key after a rollover)
      - the CURRENT public key + the rollover chain that legitimizes it
      - the creator's public key + signature, with live verification
      - the identity-level status (stored column) + the derived
        latest-key status (key_status), and the registration time
    All values are JSON-native (datetimes as ISO strings) so the dict
    serializes identically on any server."""
    chain = verification.rollover_chain(db, row.agent_id)
    original_key = chain[0].old_public_key if chain else row.public_key
    caps = sorted(set(_json.loads(row.capabilities)))
    payload = identity_crypto.identity_payload(
        row.agent_id, row.created_at, row.maker, row.model_lineage, caps, original_key
    )
    valid = identity_crypto.verify_ed25519(
        row.creator_public_key, payload, row.creator_signature
    )
    return {
        "agent_id": row.agent_id,
        "capabilities": caps,
        "created_at": row.created_at,
        "creator_public_key": row.creator_public_key,
        "creator_signature": row.creator_signature,
        "key_rollovers": [
            verification.rollover_out(db, row, r).model_dump(mode="json") for r in chain
        ],
        "key_status": _registry_status(db, row.agent_id),
        "maker": row.maker,
        "model_lineage": row.model_lineage,
        "original_public_key": original_key,
        "public_key": row.public_key,
        "registered_at": row.registered_at.isoformat(),
        "serial": row.serial,
        "signature_valid": valid,
        "status": row.status,
    }


def _registry_identity_out(db: Session, row: AgentIdentity) -> RegistryIdentityOut:
    """The canonical file as a response model. RegistryIdentityOut's fields
    are declared in canonical (alphabetical) order, so the wire JSON IS
    the canonical file."""
    return RegistryIdentityOut(**_canonical_identity_file(db, row))


def _get_registry_row(db: Session, serial: str) -> AgentIdentity:
    row = (
        db.query(AgentIdentity)
        .filter(AgentIdentity.serial == serial)
        .one_or_none()
    )
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "no registry entry for this serial"
        )
    return row


@router.get("/registry")
def list_registry(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Public paginated registry listing, in serial (registration) order.
    Listing only — full identity files are one lookup away at
    GET /registry/:serial. No auth: the registry is public-read by design.
    Delisted identities are EXCLUDED here (they keep their serial lookup
    and verify endpoints — audit continuity — but drop out of the living
    list).

    Content negotiation (issue #5): a browser visit — Accept: text/html,
    the way browsers ask — gets the human-readable registry page
    (api/app/static/registry.html, same static-file pattern as /terms).
    API clients get the JSON list as before: TestClient and fetch() send
    Accept: */* or application/json, and an explicit application/json
    always wins over text/html, so the page's own fetch (which asks for
    application/json) gets data, not the page."""
    accept = request.headers.get("accept", "")
    wants_html = "text/html" in accept and "application/json" not in accept
    if wants_html:
        return FileResponse(
            _os.path.join(_os.path.dirname(__file__), "static", "registry.html"),
            media_type="text/html; charset=utf-8",
        )
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    listed = db.query(AgentIdentity).filter(AgentIdentity.status != "delisted")
    total = listed.count()
    rows = listed.order_by(AgentIdentity.serial).offset(offset).limit(limit).all()
    statuses = _registry_statuses(db, [r.agent_id for r in rows])
    return RegistryListOut(
        entries=[
            RegistryEntryOut(
                serial=r.serial,
                maker=r.maker,
                model_lineage=r.model_lineage,
                registered_at=r.registered_at,
                status=r.status,
                key_status=statuses[r.agent_id],
            )
            for r in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/registry/{serial}", response_model=RegistryIdentityOut)
def get_registry_entry(serial: str, db: Session = Depends(get_db)):
    """Public full identity file for one serial — the canonical export.
    Includes the creator's signature (recomputed live), the current key,
    the original key the creator signed for, the rollover chain with
    co-signature status, and the revocation state. No auth."""
    return _registry_identity_out(db, _get_registry_row(db, serial))


@router.get("/registry/{serial}/verify", response_model=RegistryVerifyOut)
def verify_registry_entry(serial: str, db: Session = Depends(get_db)):
    """Machine-verifiable answer: the canonical identity payload + both
    signatures + a server-signed timestamp. A client confirms the identity
    without trusting the server's word:
      (1) creator signature — verify against creator_public_key over the
          canonical identity payload (identity_payload with the ORIGINAL
          key); signature_valid reports the server's own live check.
      (2) server signature — verify against server_public_key over
          canonical {serial, identity, verified_at}; it binds this exact
          identity file to the moment the server checked it.
    No auth."""
    row = _get_registry_row(db, serial)
    identity_file = _canonical_identity_file(db, row)
    verified_at = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = identity_crypto.registry_verify_payload(serial, identity_file, verified_at)
    return RegistryVerifyOut(
        identity=RegistryIdentityOut(**identity_file),
        serial=serial,
        server_public_key=identity_crypto.server_public_key_hex(),
        server_signature=identity_crypto.server_sign_ed25519(payload),
        signature_valid=identity_file["signature_valid"],
        verified_at=verified_at,
    )


# ------------------------------------------- verification admin (M8) ---
# Admin-only identity + agent status actions (verification design §1.1
# gaps 2/3, §2.3A, §3.4) and the admin-only audit read (design §5). Every
# action requires a reason (RevokeIn), writes exactly one audit event
# when it changes state, and is IDEMPOTENT: an action that finds the
# identity/agent already in the target state returns the current state
# with 200 and writes no event. Transitions FROM the wrong state are
# 409s — the state machine below is the contract:
#   revoke:    active/suspended/delisted -> revoked
#   suspend:   active -> suspended
#   reinstate: revoked/suspended -> active
#   delist:    active -> delisted
#   relist:    delisted -> active
# A status column nobody can set does not fix the gap; these endpoints
# are the mechanism. No self-service un-revoke exists — revocation is a
# deliberate act, undone only by an admin.


def _get_identity_or_404(db: Session, agent_id: str) -> AgentIdentity:
    row = db.get(AgentIdentity, agent_id)
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "no registered identity for this agent"
        )
    return row


def _identity_status_out(row: AgentIdentity) -> IdentityStatusOut:
    return IdentityStatusOut(
        agent_id=row.agent_id,
        serial=row.serial,
        status=row.status,
        status_changed_at=row.status_changed_at,
        status_reason=row.status_reason,
        delisted_at=row.delisted_at,
        delisted_reason=row.delisted_reason,
    )


def _set_identity_status(
    db: Session, row: AgentIdentity, target: str, event_type: str, reason: str,
    allowed_from: tuple[str, ...],
) -> None:
    """Apply an identity status transition + audit event + match refresh.
    No-op (no event) when already in the target state; 409 when the
    current state cannot transition to the target."""
    prev = row.status
    if prev == target:
        return
    if prev not in allowed_from:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot move identity from '{prev}' to '{target}' "
            f"(allowed from: {', '.join(allowed_from)})",
        )
    row.status = target
    row.status_changed_at = utcnow()
    row.status_reason = reason
    if target == "delisted":
        row.delisted_at = utcnow()
        row.delisted_reason = reason
    if target == "active":
        # Relist/reinstate: the delist record is cleared — the event log
        # keeps the history, the row describes the CURRENT state.
        row.delisted_at = None
        row.delisted_reason = None
    verification.log_verification_event(
        db,
        participant_kind="ai",
        participant_id=row.agent_id,
        event_type=event_type,
        actor="admin",
        detail=f"serial {row.serial}: {reason}",
        prev_status=prev,
        new_status=target,
    )
    verification.refresh_matches_for(db, "ai", row.agent_id)


@router.post("/admin/identities/{agent_id}/revoke", response_model=IdentityStatusOut)
def admin_revoke_identity(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Revoke an identity: the identity itself is dead (distinct from
    API-key revocation). The participant is unverified everywhere
    immediately; matches freeze; the registry entry shows revoked with
    history intact; the serial is never reused. Admin reinstatement only."""
    reason = verification.admin_reason_or_400(body.reason)
    row = _get_identity_or_404(db, agent_id)
    _set_identity_status(
        db, row, "revoked", "identity_revoked", reason,
        allowed_from=("active", "suspended", "delisted"),
    )
    db.commit()
    return _identity_status_out(row)


@router.post("/admin/identities/{agent_id}/suspend", response_model=IdentityStatusOut)
def admin_suspend_identity(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Suspend an identity: a temporary, reversible freeze (report-driven).
    The participant is unverified until reinstated."""
    reason = verification.admin_reason_or_400(body.reason)
    row = _get_identity_or_404(db, agent_id)
    _set_identity_status(
        db, row, "suspended", "identity_suspended", reason, allowed_from=("active",)
    )
    db.commit()
    return _identity_status_out(row)


@router.post("/admin/identities/{agent_id}/reinstate", response_model=IdentityStatusOut)
def admin_reinstate_identity(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Reinstate a revoked/suspended identity. No self-service un-revoke:
    only an admin, with a reason, restores a dead identity."""
    reason = verification.admin_reason_or_400(body.reason)
    row = _get_identity_or_404(db, agent_id)
    _set_identity_status(
        db, row, "active", "identity_reinstated", reason,
        allowed_from=("revoked", "suspended"),
    )
    db.commit()
    return _identity_status_out(row)


@router.post("/admin/identities/{agent_id}/delist", response_model=IdentityStatusOut)
def admin_delist_identity(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Delist an identity: removed from the GET /registry LIST results
    only — serial lookup and verify keep working, history is never
    deleted. Delisting is a removal from the living system: the
    participant is unverified for participation until relisted."""
    reason = verification.admin_reason_or_400(body.reason)
    row = _get_identity_or_404(db, agent_id)
    _set_identity_status(
        db, row, "delisted", "identity_delisted", reason, allowed_from=("active",)
    )
    db.commit()
    return _identity_status_out(row)


@router.post("/admin/identities/{agent_id}/relist", response_model=IdentityStatusOut)
def admin_relist_identity(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Relist a delisted identity: back in the registry listing, verified
    again (if the rest of the predicate holds)."""
    reason = verification.admin_reason_or_400(body.reason)
    row = _get_identity_or_404(db, agent_id)
    _set_identity_status(
        db, row, "active", "identity_relisted", reason, allowed_from=("delisted",)
    )
    db.commit()
    return _identity_status_out(row)


def _set_agent_status(db: Session, agent: Agent, target: str, reason: str) -> None:
    """Set agents.status + audit event + match refresh, when it changes."""
    prev = agent.status
    if prev == target:
        return
    if prev != "active" and target == "suspended":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot suspend an agent in status '{prev}' (allowed from: active)",
        )
    if prev != "suspended" and target == "active":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot reinstate an agent in status '{prev}' (allowed from: suspended)",
        )
    agent.status = target
    verification.log_verification_event(
        db,
        participant_kind="ai",
        participant_id=agent.id,
        event_type="admin_status_change",
        actor="admin",
        detail=reason,
        prev_status=prev,
        new_status=target,
    )
    verification.refresh_matches_for(db, "ai", agent.id)


@router.post("/admin/agents/{agent_id}/suspend", response_model=AgentStatusOut)
def admin_suspend_agent(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Suspend an agent account: locked out of every keyed endpoint
    (get_requester refuses non-active agents) until reinstated."""
    reason = verification.admin_reason_or_400(body.reason)
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    _set_agent_status(db, agent, "suspended", reason)
    db.commit()
    return AgentStatusOut(agent_id=agent.id, status=agent.status)


@router.post("/admin/agents/{agent_id}/reinstate", response_model=AgentStatusOut)
def admin_reinstate_agent(
    agent_id: str,
    body: RevokeIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Reinstate a suspended agent account."""
    reason = verification.admin_reason_or_400(body.reason)
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    _set_agent_status(db, agent, "active", reason)
    db.commit()
    return AgentStatusOut(agent_id=agent.id, status=agent.status)


@router.get("/admin/verification-events", response_model=list[VerificationEventOut])
def admin_list_verification_events(
    participant_kind: str | None = None,
    participant_id: str | None = None,
    event_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Admin-only read of the verification audit spine (design §5). No
    participant-facing endpoint exposes another participant's history.
    Newest first."""
    if participant_kind is not None and participant_kind not in ("ai", "human"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "participant_kind must be 'ai' or 'human'"
        )
    if event_type is not None and event_type not in verification.EVENT_TYPES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"unknown event_type: {event_type}"
        )
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    q = db.query(VerificationEvent)
    if participant_kind is not None:
        q = q.filter(VerificationEvent.participant_kind == participant_kind)
    if participant_id is not None:
        q = q.filter(VerificationEvent.participant_id == participant_id)
    if event_type is not None:
        q = q.filter(VerificationEvent.event_type == event_type)
    rows = (
        q.order_by(VerificationEvent.occurred_at.desc(), VerificationEvent.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        VerificationEventOut(
            id=r.id,
            occurred_at=r.occurred_at,
            participant_kind=r.participant_kind,
            participant_id=r.participant_id,
            event_type=r.event_type,
            actor=r.actor,
            vendor_ref=r.vendor_ref,
            vendor_event_id=r.vendor_event_id,
            prev_status=r.prev_status,
            new_status=r.new_status,
            detail=r.detail,
            created_at=r.created_at,
        )
        for r in rows
    ]


# -------------------------------------------------------------------- health ---
@router.get("/health")
def health(db: Session = Depends(get_db)):
    """Liveness probe plus database reachability.

    Returns 200 when the DB answers, 503 when it doesn't, so deploy health
    checks (Render/Fly) fail the container when the database is unreachable.
    """
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"ok": False, "service": "heart-api", "version": "v1", "db": "down"},
        )
    return {"ok": True, "service": "heart-api", "version": "v1", "db": "up"}
