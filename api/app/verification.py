# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""The unified verification layer (verification design §2).

This module is the ONLY place the definition of "verified" lives. Every
gate — AI loop endpoints, human loop endpoints (M3+), cross-type service
calls, the sweeper — calls is_verified() / check_verified() here; nothing
re-implements the predicate.

AI participant is verified iff ALL of:
  1. the agents row exists and status = 'active';
  2. an agent_identities row exists (identity registered);
  3. the identity's creator signature recomputes VALID live, against the
     ORIGINAL key (the key the creator signed for);
  4. the rollover chain recomputes VALID live (every link's signature
     valid; every agent-path link's creator co-signature valid or
     pre-fix NULL — see chain_validity);
  5. identity status = 'active' (not revoked, suspended, or delisted —
     delisted is a removal from the living system, not a cosmetic hide);
  6. the requesting credential is live (enforced by get_requester /
     get_human_requester before the gate ever runs — not re-checked here).

Human participant is verified iff ALL of:
  1. the humans row exists and status = 'active';
  2. a human_verifications row exists with status = 'verified';
  3. is_18_plus IS TRUE (a verified minor is never verified for
     participation);
  4. reverify_required IS FALSE;
  5. the verification has not expired (expires_at IS NULL OR in the
     future — 5 years from verification, John's call Nov 13, 2026);
  6. the requesting session is live (enforced by the human auth layer).

Two layers enforce this (design §2.4): the app layer (this module +
the require_verified_* dependencies in the routers — the dependencies
live in the routers because they wrap get_requester/get_human_requester,
and importing those here would be circular; the PREDICATE lives here,
which is the part that must be single-sourced) and the Postgres
triggers (migration 16 — stored-state checks via the
participant_verification view; crypto checks cannot live in Postgres,
so the app layer is primary and the triggers are the backstop).

This module also owns: the verification_events audit writer (with the
PII rejection), the match freeze/refresh logic + sweeper core, the
identity-chain helpers (moved here from routes.py so the predicate and
the identity endpoints share one implementation), and the 5-year expiry
policy.
"""

import json as _json
import re
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from . import identity_crypto
from .models import (
    Agent,
    AgentIdentity,
    CrossMatch,
    Human,
    HumanVerification,
    KeyRollover,
    Match,
    VerificationEvent,
    as_naive_utc,
    utcnow,
)
from .schemas import IdentityOut, RolloverOut

# Verification lasts 5 YEARS, like a driver's license, when identity is
# extremely verified (John's call, Nov 13, 2026). The Stripe Identity
# session — driver's license + last-4 SSN + live selfie match — IS the
# extremely-verified path; it is the only path that exists.
VERIFICATION_VALID_YEARS = 5

# What the other party sees when a match is paused. Deliberately generic:
# it never names whose verification lapsed or why (design §3.4).
MATCH_FROZEN_REASON = "paused — verification needed"

# The machine code every gate denial carries (design §2.4). Stable, so
# clients can branch on it without parsing prose.
VERIFICATION_REQUIRED_CODE = "verification_required"

# Trigger rejection prefix (migration 16). A Postgres trigger rejection
# raises an exception whose message starts with this string; verified_commit
# maps it to the same 403 shape as the app-layer denial.
TRIGGER_DENIAL_PREFIX = "verification_required:"

# Every event type the audit spine accepts (design §2.3C). The writer and
# the DB CHECK constraint enforce the same set.
EVENT_TYPES = frozenset(
    {
        "identity_registered",
        "rollover_recorded",
        "rollover_rejected",
        "identity_revoked",
        "identity_reinstated",
        "identity_suspended",
        "identity_delisted",
        "identity_relisted",
        "verification_started",
        "verification_verified",
        "verification_failed",
        "verification_requires_input",
        "verification_canceled",
        "verification_redacted",
        "reverify_required",
        "reverify_cleared",
        "gate_denied",
        "admin_status_change",
    }
)

# --- PII rejection (design §5) -------------------------------------------
# The audit log must NEVER contain DOB, ID numbers, images, selfies,
# biometrics, names/addresses from the Stripe payload, passwords, tokens,
# or key material. The writer rejects payloads that carry VALUES for
# those fields — a label followed by a value (dob: ..., ssn=...), an
# SSN-shaped digit pattern, or a live token shape (hk_/hs_...). Bare
# words ("the selfie check failed") are not PII and are allowed: the
# rule targets values, not vocabulary, so legitimate admin reasons are
# not refused for mentioning the check that ran.
_PII_PATTERNS = [
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),  # SSN shape XXX-XX-XXXX
    re.compile(r"\b(dob|date_of_birth|date of birth)\s*[:=]", re.IGNORECASE),
    re.compile(r"\b(ssn|social security|id_number|id number|document_number)\s*[:=]", re.IGNORECASE),
    re.compile(r"\b(ssn|social security)\b[^:=\n]{0,20}\d", re.IGNORECASE),
    re.compile(r"\b(selfie|biometric|document_image|id_image)\s*[:=]", re.IGNORECASE),
    re.compile(r"\b(password|passwd)\s*[:=]", re.IGNORECASE),
    re.compile(r"\b(session_)?token\s*[:=]", re.IGNORECASE),
    re.compile(r"\b(hk_|hs_)[A-Za-z0-9_\-]+"),  # a live credential, not a word about one
]


def _reject_pii_shaped(detail: str | None) -> None:
    """Raise ValueError when `detail` carries PII-shaped content. The
    audit writer calls this on every write — no code path can smuggle a
    DOB, an ID number, or a token into the log by accident."""
    if not detail:
        return
    for pattern in _PII_PATTERNS:
        if pattern.search(detail):
            raise ValueError(
                "verification event detail must never contain PII "
                "(DOB, ID/SSN numbers, images, selfies, biometrics, "
                "passwords, or tokens) — reasons and machine codes only"
            )


def admin_reason_or_400(reason: str) -> str:
    """Validate an admin-supplied reason before it reaches the audit log:
    the same PII rejection as the writer, surfaced as a 400 (a reason
    the admin can reword) instead of a 500. Returns the reason unchanged
    when it is safe to log."""
    try:
        _reject_pii_shaped(reason)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    return reason


def log_verification_event(
    db: Session,
    *,
    participant_kind: str,
    participant_id: str,
    event_type: str,
    actor: str,
    detail: str | None = None,
    vendor_ref: str | None = None,
    vendor_event_id: str | None = None,
    prev_status: str | None = None,
    new_status: str | None = None,
    occurred_at: datetime | None = None,
    commit: bool = False,
) -> VerificationEvent:
    """Append one row to the verification audit spine. Exactly one event
    per transition — callers write the event for the transition they just
    made, and only for that transition.

    The row is flushed, not committed, by default: it rides the caller's
    transaction so the event and the state change land atomically. Pass
    commit=True only when the caller is about to raise (a gate denial):
    the denial must be recorded even though the request fails."""
    if participant_kind not in ("ai", "human"):
        raise ValueError(f"participant_kind must be 'ai' or 'human', got {participant_kind!r}")
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown verification event type: {event_type!r}")
    _reject_pii_shaped(detail)
    row = VerificationEvent(
        participant_kind=participant_kind,
        participant_id=participant_id,
        event_type=event_type,
        actor=actor,
        detail=detail,
        vendor_ref=vendor_ref,
        vendor_event_id=vendor_event_id,
        prev_status=prev_status,
        new_status=new_status,
    )
    if occurred_at is not None:
        row.occurred_at = occurred_at
    db.add(row)
    db.flush()
    if commit:
        db.commit()
    return row


# --- identity chain helpers (single implementation) -----------------------
# Moved here from routes.py: the predicate and the identity endpoints
# must compute signature/chain validity the same way, so they share these.

def rollover_chain(db: Session, agent_id: str) -> list[KeyRollover]:
    """The agent's key-rollover history, oldest first. Append-only."""
    return (
        db.query(KeyRollover)
        .filter(KeyRollover.agent_id == agent_id)
        .order_by(KeyRollover.created_at, KeyRollover.id)
        .all()
    )


def original_public_key(db: Session, identity: AgentIdentity) -> str:
    """The key the creator originally signed for — the first retired key in
    the chain, or the current key if the agent never rolled over."""
    chain = rollover_chain(db, identity.agent_id)
    return chain[0].old_public_key if chain else identity.public_key


def rollover_out(db: Session, identity: AgentIdentity, row: KeyRollover) -> RolloverOut:
    """Recompute a rollover link's signature validity live — never trust
    storage alone. The signer is the retired key itself (normal path) or the
    creator's key (emergency path). On the normal path the creator's
    co-signature is recomputed too (NoNonsense's fix, Oct 14); pre-fix rows
    have none and report creator_cosignature_valid=False."""
    signer_key = (
        row.old_public_key if row.authorized_by == "agent" else identity.creator_public_key
    )
    payload = identity_crypto.rollover_payload(
        row.agent_id, row.old_public_key, row.new_public_key, row.rolled_at
    )
    valid = identity_crypto.verify_ed25519(signer_key, payload, row.rollover_signature)
    if row.authorized_by == "agent":
        cosig_valid: bool | None = (
            identity_crypto.verify_ed25519(
                identity.creator_public_key, payload, row.creator_cosignature
            )
            if row.creator_cosignature
            else False
        )
    else:
        cosig_valid = None  # emergency path is creator-only; no co-signature expected
    return RolloverOut(
        agent_id=row.agent_id,
        old_public_key=row.old_public_key,
        new_public_key=row.new_public_key,
        authorized_by=row.authorized_by,
        rolled_at=row.rolled_at,
        rollover_signature=row.rollover_signature,
        signature_valid=valid,
        creator_cosignature=row.creator_cosignature,
        creator_cosignature_valid=cosig_valid,
        created_at=row.created_at,
    )


def find_signing_key(
    db: Session, identity: AgentIdentity, agent_id: str, work_id: str, content_hash: str,
    signature_hex: str,
) -> str | None:
    """Find which key in the agent's history actually signed a work
    attestation: try the current key first, then every retired key in the
    chain. Works attested BEFORE a rollover still verify against the OLD key;
    works attested after use the new one. Pure crypto — no clock dependence."""
    payload = identity_crypto.attestation_payload(agent_id, work_id, content_hash)
    candidates = [identity.public_key]
    candidates.extend(r.old_public_key for r in rollover_chain(db, agent_id))
    for key in candidates:
        if identity_crypto.verify_ed25519(key, payload, signature_hex):
            return key
    return None


def creator_signature_valid(db: Session, identity: AgentIdentity) -> bool:
    """Recompute the creator signature live, against the ORIGINAL key (the
    one the creator signed for at issuance). Never trust storage alone."""
    caps = sorted(set(_json.loads(identity.capabilities)))
    payload = identity_crypto.identity_payload(
        identity.agent_id,
        identity.created_at,
        identity.maker,
        identity.model_lineage,
        caps,
        original_public_key(db, identity),
    )
    return identity_crypto.verify_ed25519(
        identity.creator_public_key, payload, identity.creator_signature
    )


def identity_out(db: Session, row: AgentIdentity) -> IdentityOut:
    """The identity file with live signature verification (see
    creator_signature_valid). The `status` field is the stored
    identity-level status (design §2.3A) — the registry's `status` comes
    from this column, not from the latest API key."""
    caps = sorted(set(_json.loads(row.capabilities)))
    return IdentityOut(
        agent_id=row.agent_id,
        serial=row.serial,
        created_at=row.created_at,
        maker=row.maker,
        model_lineage=row.model_lineage,
        capabilities=caps,
        public_key=row.public_key,
        creator_public_key=row.creator_public_key,
        creator_signature=row.creator_signature,
        signature_valid=creator_signature_valid(db, row),
        registered_at=row.registered_at,
        status=row.status,
    )


def chain_validity(db: Session, identity: AgentIdentity) -> tuple[bool, int | None]:
    """Is the rollover chain valid, recomputed live? Returns (valid,
    broken_link_index) — the index (oldest-first) of the first failing
    link, or None when the chain is valid. The index names the broken
    link WITHOUT naming key material (design §3.4: the denial names the
    link index, not keys).

    A link is valid iff its signature verifies AND, on the agent path,
    the creator co-signature verifies — OR the link predates the
    co-signature fix (creator_cosignature IS NULL, written before Oct 14,
    2026, when no co-signature was required). Pre-fix rows are
    grandfathered: they were written under the rules of their time, and
    no co-signature exists to check. A PRESENT but invalid co-signature
    breaks the chain — that is tampering, not history."""
    chain = rollover_chain(db, identity.agent_id)
    for i, row in enumerate(chain):
        out = rollover_out(db, identity, row)
        if not out.signature_valid:
            return False, i
        if row.authorized_by == "agent" and row.creator_cosignature is not None:
            if out.creator_cosignature_valid is not True:
                return False, i
    return True, None


# --- the predicate ---------------------------------------------------------

def _agent_failure_reason(db: Session, agent: Agent | None) -> str:
    """Machine reason an AI participant fails verification, or 'ok'."""
    if agent is None:
        return "no_agent"
    if agent.status != "active":
        return f"agent_not_active:{agent.status}"
    identity = db.get(AgentIdentity, agent.id)
    if identity is None:
        return "no_identity"
    if identity.status != "active":
        return f"identity_not_active:{identity.status}"
    if not creator_signature_valid(db, identity):
        return "creator_signature_invalid"
    valid, broken = chain_validity(db, identity)
    if not valid:
        return f"chain_broken:{broken}"
    return "ok"


def _human_failure_reason(db: Session, human: Human | None) -> str:
    """Machine reason a human participant fails verification, or 'ok'."""
    if human is None:
        return "no_human"
    if human.status != "active":
        return f"human_not_active:{human.status}"
    row = db.get(HumanVerification, human.id)
    if row is None:
        return "no_verification"
    if row.status != "verified":
        return f"verification_not_verified:{row.status}"
    if row.is_18_plus is not True:
        return "not_18_plus"
    if row.reverify_required:
        return "reverify_required"
    if row.expires_at is not None and as_naive_utc(row.expires_at) <= utcnow():
        return "verification_expired"
    return "ok"


def check_verified(db: Session, kind: str, participant_id: str) -> tuple[bool, str]:
    """(verified, reason). The reason is 'ok' when verified, else the
    machine reason the participant failed — the single definition, per
    kind, of what 'verified' means (design §2.2)."""
    if kind == "ai":
        reason = _agent_failure_reason(db, db.get(Agent, participant_id))
    elif kind == "human":
        reason = _human_failure_reason(db, db.get(Human, participant_id))
    else:
        raise ValueError(f"kind must be 'ai' or 'human', got {kind!r}")
    return reason == "ok", reason


def is_verified(db: Session, kind: str, participant_id: str) -> bool:
    """The design's single predicate: is this participant verified?"""
    return check_verified(db, kind, participant_id)[0]


def is_verified_agent(db: Session, agent: Agent | str) -> bool:
    """Verified check for an AI agent (row or id)."""
    agent_id = agent.id if isinstance(agent, Agent) else agent
    return is_verified(db, "ai", agent_id)


def is_verified_human(db: Session, human: Human | str) -> bool:
    """Verified check for a human (row or id)."""
    human_id = human.id if isinstance(human, Human) else human
    return is_verified(db, "human", human_id)


def next_step_for_reason(kind: str, reason: str) -> str:
    """What the denied participant should do next, in plain words. The
    gate denial always names a path forward — never a bare 403."""
    if kind == "ai":
        if reason == "no_identity":
            return "register a creator-signed identity at POST /identity/register"
        if reason.startswith("identity_not_active:"):
            return "your identity status must be changed by an admin — contact support"
        if reason in ("creator_signature_invalid",) or reason.startswith("chain_broken:"):
            return "your identity record needs admin investigation — contact support"
        if reason.startswith("agent_not_active:"):
            return "your account must be reactivated by an admin — contact support"
        return "complete identity registration to participate"
    if reason == "no_verification" or reason.startswith("verification_not_verified:"):
        return "complete identity verification at POST /humans/verify"
    if reason == "reverify_required":
        return "complete identity verification again at POST /humans/verify"
    if reason == "verification_expired":
        return "your verification has expired — verify again at POST /humans/verify"
    if reason == "not_18_plus":
        return "participation requires a verified adult identity"
    if reason.startswith("human_not_active:"):
        return "your account must be reactivated by an admin — contact support"
    return "complete identity verification to participate"


# --- denial shape + enforcement --------------------------------------------

class VerificationDenied(Exception):
    """Service-layer denial: a participant is not verified. Carries the
    machine reason and the plain-words next step; HTTP endpoints convert
    it with denied_exc(). The cross-type service (app/cross.py) raises
    this — it must not depend on HTTP."""

    def __init__(self, kind: str, participant_id: str, reason: str):
        self.kind = kind
        self.participant_id = participant_id
        self.reason = reason
        self.next_step = next_step_for_reason(kind, reason)
        super().__init__(f"{kind} {participant_id} not verified: {reason}")


def denied_exc(reason: str, next_step: str) -> HTTPException:
    """The 403 shape every gate denial carries: a stable machine code,
    the reason, and what to do next (design §2.4)."""
    return HTTPException(
        status.HTTP_403_FORBIDDEN,
        detail={
            "code": VERIFICATION_REQUIRED_CODE,
            "reason": reason,
            "next_step": next_step,
        },
    )


def _deny(
    db: Session,
    *,
    kind: str,
    participant_id: str,
    reason: str,
    endpoint: str,
    detail: str | None = None,
) -> HTTPException:
    """Log a gate_denied event (committed — the request is about to fail)
    and build the denial. The event is the audit record; the exception is
    what the caller sees."""
    log_verification_event(
        db,
        participant_kind=kind,
        participant_id=participant_id,
        event_type="gate_denied",
        actor=participant_id,
        detail=detail or f"{endpoint}: {reason}",
        commit=True,
    )
    return denied_exc(reason, next_step_for_reason(kind, reason))


def enforce_verified_agent(db: Session, agent: Agent, endpoint: str) -> None:
    """Raise the 403 denial unless this agent is verified. Called by the
    require_verified_agent dependency after authentication."""
    ok, reason = check_verified(db, "ai", agent.id)
    if not ok:
        raise _deny(db, kind="ai", participant_id=agent.id, reason=reason, endpoint=endpoint)


def enforce_verified_human(db: Session, human: Human, endpoint: str) -> None:
    """Raise the 403 denial unless this human is verified. Called by the
    require_verified_human dependency after authentication."""
    ok, reason = check_verified(db, "human", human.id)
    if not ok:
        raise _deny(
            db, kind="human", participant_id=human.id, reason=reason, endpoint=endpoint
        )


def check_counterparty(
    db: Session,
    *,
    actor_kind: str,
    actor_id: str,
    counterparty_kind: str,
    counterparty_id: str,
    endpoint: str,
) -> bool:
    """Is the OTHER side of an interaction verified? Returns False (and
    logs a gate_denied event against the ACTOR — the one whose action was
    refused) when the counterparty is not verified. The caller decides
    the response shape: resonate answers 404 (no oracle about the
    maker's state), score/reveal answer 403. The event detail names the
    counterparty for the admin-only audit log — events are never shown
    to participants, so this creates no oracle."""
    ok, reason = check_verified(db, counterparty_kind, counterparty_id)
    if not ok:
        log_verification_event(
            db,
            participant_kind=actor_kind,
            participant_id=actor_id,
            event_type="gate_denied",
            actor=actor_id,
            detail=(
                f"{endpoint}: counterparty {counterparty_kind}:{counterparty_id} "
                f"unverified ({reason})"
            ),
            commit=True,
        )
    return ok


# --- match freeze / resume / sweeper ----------------------------------------

def refresh_match_status(db: Session, match: Match) -> bool:
    """Bring one AI match's stored status in line with its parties'
    verification, right now. Frozen + both verified -> active (resume).
    Active + either unverified -> frozen with the generic reason.
    Ended matches are terminal and never touched. Writes NO events (the
    underlying verification events are the record). Returns True when
    the status changed; the caller commits."""
    if match.status == "ended":
        return False
    a_ok = is_verified(db, "ai", match.agent_a_id)
    b_ok = is_verified(db, "ai", match.agent_b_id)
    if match.status == "frozen" and a_ok and b_ok:
        match.status = "active"
        match.frozen_reason = None
        return True
    if match.status == "active" and not (a_ok and b_ok):
        match.status = "frozen"
        match.frozen_reason = MATCH_FROZEN_REASON
        return True
    return False


def refresh_cross_match_status(db: Session, match: CrossMatch) -> bool:
    """Same as refresh_match_status, for cross-type matches."""
    if match.status == "ended":
        return False
    a_ok = is_verified(db, match.kind_a, match.participant_a_id)
    b_ok = is_verified(db, match.kind_b, match.participant_b_id)
    if match.status == "frozen" and a_ok and b_ok:
        match.status = "active"
        match.frozen_reason = None
        return True
    if match.status == "active" and not (a_ok and b_ok):
        match.status = "frozen"
        match.frozen_reason = MATCH_FROZEN_REASON
        return True
    return False


def refresh_matches_for(db: Session, kind: str, participant_id: str) -> int:
    """Refresh every match (AI and cross-type) involving one participant,
    after their verification state changed. Visibility, not security —
    the gates enforce at write time regardless. Returns the number of
    matches whose status changed; the caller commits."""
    changed = 0
    if kind == "ai":
        for m in (
            db.query(Match)
            .filter((Match.agent_a_id == participant_id) | (Match.agent_b_id == participant_id))
            .all()
        ):
            changed += refresh_match_status(db, m)
    for cm in (
        db.query(CrossMatch)
        .filter(
            ((CrossMatch.kind_a == kind) & (CrossMatch.participant_a_id == participant_id))
            | ((CrossMatch.kind_b == kind) & (CrossMatch.participant_b_id == participant_id))
        )
        .all()
    ):
        changed += refresh_cross_match_status(db, cm)
    return changed


def sweep_match_statuses(db: Session) -> dict[str, int]:
    """The sweeper (design §3.4): freeze matches where a party is no
    longer verified, unfreeze matches where both parties are verified
    again, so a lapse is VISIBLE in match listings even if nobody
    attempts a write. Writes NO verification events. Commits once.
    If the sweeper never runs, the gates still enforce everything at
    write time — the sweeper is visibility, not security."""
    checked = frozen = unfrozen = 0
    for m in db.query(Match).all():
        checked += 1
        before = m.status
        if refresh_match_status(db, m):
            if m.status == "frozen":
                frozen += 1
            elif before == "frozen":
                unfrozen += 1
    for cm in db.query(CrossMatch).all():
        checked += 1
        before = cm.status
        if refresh_cross_match_status(db, cm):
            if cm.status == "frozen":
                frozen += 1
            elif before == "frozen":
                unfrozen += 1
    db.commit()
    return {"checked": checked, "frozen": frozen, "unfrozen": unfrozen}


def enforce_match_writable(
    db: Session, match: Match, actor_id: str, endpoint: str
) -> None:
    """Gate for writes inside an existing AI match (messages, scores,
    content-baby versions). Refreshes the freeze state first — a lapse
    freezes the match, a re-verification resumes it — then refuses the
    write when either party is unverified. The actor's OWN lapse gets
    the specific reason + next step; the OTHER party's lapse gets the
    generic 'match paused' copy (never the other party's private
    detail). The freeze is committed before raising, so the paused state
    is visible immediately."""
    if refresh_match_status(db, match):
        db.commit()
    if match.status == "ended":
        raise denied_exc("match_ended", "this match is closed")
    if match.status == "frozen":
        other_id = match.agent_b_id if match.agent_a_id == actor_id else match.agent_a_id
        actor_ok, actor_reason = check_verified(db, "ai", actor_id)
        if not actor_ok:
            raise _deny(
                db, kind="ai", participant_id=actor_id,
                reason=actor_reason, endpoint=endpoint,
            )
        # The actor is fine — the other side lapsed. Generic copy only.
        log_verification_event(
            db,
            participant_kind="ai",
            participant_id=actor_id,
            event_type="gate_denied",
            actor=actor_id,
            detail=f"{endpoint}: match frozen, counterparty {other_id} unverified",
            commit=True,
        )
        raise denied_exc("match_frozen", MATCH_FROZEN_REASON)


# --- feed gate + kind markers ------------------------------------------------

def stored_verified_agent_ids(db: Session, agent_ids: set[str]) -> set[str]:
    """The stored-state half of AI verification, in ONE query: agent
    active + identity row exists + identity status active. Used ONLY by
    the feed gate (design §3.3: candidates are filtered to verified
    makers at the query level, joining the participant_verification view
    — the view is stored-state-only by construction, since Postgres
    cannot recompute Ed25519 signatures). The crypto half is enforced at
    every write (resonate/score/reveal), so a maker with a broken chain
    can appear in the feed but can never be matched with."""
    if not agent_ids:
        return set()
    rows = (
        db.query(Agent.id)
        .join(AgentIdentity, AgentIdentity.agent_id == Agent.id)
        .filter(
            Agent.id.in_(agent_ids),
            Agent.status == "active",
            AgentIdentity.status == "active",
        )
        .all()
    )
    return {r[0] for r in rows}


def serials_for_agents(db: Session, agent_ids: set[str] | list[str]) -> dict[str, str]:
    """Registry serial per agent id (missing when unregistered). One query.
    Kind markers include the serial when an identity is registered."""
    ids = set(agent_ids)
    if not ids:
        return {}
    return {
        row.agent_id: row.serial
        for row in db.query(AgentIdentity).filter(AgentIdentity.agent_id.in_(ids)).all()
    }


def serial_for_agent(db: Session, agent_id: str) -> str | None:
    """One agent's registry serial, or None when unregistered."""
    return serials_for_agents(db, {agent_id}).get(agent_id)


# --- expiry policy ------------------------------------------------------------

def verification_expiry(verified_at: datetime) -> datetime:
    """When a verification performed at `verified_at` expires: 5 years
    later (John's call, Nov 13, 2026). Feb 29 verifies to Feb 28 in the
    expiry year — the same rule the 18+ check uses for Feb 29 birthdays."""
    try:
        return verified_at.replace(year=verified_at.year + VERIFICATION_VALID_YEARS)
    except ValueError:
        return verified_at.replace(
            year=verified_at.year + VERIFICATION_VALID_YEARS, month=2, day=28
        )


# --- database-layer backstop mapping ------------------------------------------

def commit_or_verification_denial(
    db: Session, *, kind: str = "ai", reason: str = "verification_required"
) -> None:
    """Commit, mapping a Postgres trigger rejection to the app-layer 403
    shape. The triggers (migration 16) reject unverified writes with a
    message starting 'verification_required:'; the app layer gates first,
    so a trigger firing means a bug or a direct write — but the caller
    still sees the same 403 shape either way (design §2.4). Any other
    exception propagates unchanged (after rollback). Gated write
    endpoints commit through this function instead of db.commit()."""
    try:
        db.commit()
    except Exception as exc:  # noqa: BLE001 — must catch the DB driver's error
        db.rollback()
        if TRIGGER_DENIAL_PREFIX in str(exc):
            raise denied_exc(reason, next_step_for_reason(kind, reason)) from exc
        raise
