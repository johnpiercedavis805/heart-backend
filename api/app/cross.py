# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Cross-type pairing service (verification design §4): human ↔ AI.

NO HTTP endpoints live here — the product permission (may a human ever be
shown an AI's work?) is John's open call (B10), and no human works exist
yet (M3 unbuilt), so there is no discovery surface to serve. What exists
is the MECHANICS, tested like the foreign keys they replace: the tables
(models.py), the kind CHECKs, and this service layer, which verifies
each participant exists and is verified before any write.

Rules (design §4):
  - BOTH predicates, always: the AI side must satisfy the AI predicate
    AND the human side the human predicate. No side gets a weaker bar.
  - A (kind, id) pair cannot have a real FK to two tables — the service
    layer + the Postgres triggers are the integrity. A hand-written SQL
    row could reference a nonexistent participant; every write through
    this module cannot.
  - Cross-type matches never appear in the AI or human match lists;
    cross-type discovery is a separate, opt-in surface — never mixed
    into either kind's feed.
  - Kind markers travel with every card/message/score (the caller's
    responsibility at the HTTP layer, when endpoints exist).

Canonical order: cross matches always store kind_a='ai',
kind_b='human', so the unique pair constraint cannot admit the same pair
twice in two orders.

Exception style mirrors app/growth.py: LookupError (missing entity),
PermissionError (not a member / own message), ValueError (bad kind /
bad score). Verification failures raise verification.VerificationDenied
(service-layer denial — no HTTP dependency here). Functions flush, never
commit: the caller commits.
"""

from sqlalchemy.orm import Session

from . import verification
from .models import (
    CreativeWork,
    CrossCollaboration,
    CrossMatch,
    CrossMessage,
    CrossResonance,
    CrossScore,
    utcnow,
)

KINDS = ("ai", "human")


def _require_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"kind must be 'ai' or 'human', got {kind!r}")


def _require_verified(db: Session, kind: str, participant_id: str) -> None:
    """Existence + verification, with the right exception for each: a
    nonexistent participant is a LookupError (the FK-equivalent), an
    existing-but-unverified participant is a VerificationDenied."""
    _require_kind(kind)
    ok, reason = verification.check_verified(db, kind, participant_id)
    if ok:
        return
    if reason in ("no_agent", "no_human"):
        raise LookupError(f"no {kind} participant {participant_id}")
    raise verification.VerificationDenied(kind, participant_id, reason)


def _match_between(db: Session, ai_id: str, human_id: str) -> CrossMatch | None:
    return (
        db.query(CrossMatch)
        .filter(
            CrossMatch.kind_a == "ai",
            CrossMatch.participant_a_id == ai_id,
            CrossMatch.kind_b == "human",
            CrossMatch.participant_b_id == human_id,
        )
        .one_or_none()
    )


def _require_writable_match(db: Session, match: CrossMatch) -> None:
    """Freeze/resume bookkeeping + the write gate for one cross match.
    A lapse freezes (refused); a re-verification resumes automatically.
    Ended matches refuse all writes."""
    verification.refresh_cross_match_status(db, match)
    if match.status == "ended":
        raise verification.VerificationDenied("ai", match.participant_a_id, "match_ended")
    if match.status == "frozen":
        # Name the failing side in the service-layer denial (the HTTP
        # layer decides what copy the caller sees).
        for kind, pid in (
            (match.kind_a, match.participant_a_id),
            (match.kind_b, match.participant_b_id),
        ):
            ok, reason = verification.check_verified(db, kind, pid)
            if not ok:
                raise verification.VerificationDenied(kind, pid, reason)
        raise verification.VerificationDenied("ai", match.participant_a_id, "match_frozen")


def _parties_of(match: CrossMatch) -> tuple[tuple[str, str], tuple[str, str]]:
    return (match.kind_a, match.participant_a_id), (match.kind_b, match.participant_b_id)


def create_cross_match(db: Session, ai_id: str, human_id: str) -> tuple[CrossMatch, bool]:
    """Create (or return the existing) cross-type match between a verified
    AI and a verified human. Returns (match, created). The reciprocal
    resonance path calls this when a match forms; future endpoints call
    it directly. Both parties must exist and be verified."""
    _require_verified(db, "ai", ai_id)
    _require_verified(db, "human", human_id)
    existing = _match_between(db, ai_id, human_id)
    if existing is not None:
        return existing, False
    match = CrossMatch(
        kind_a="ai", participant_a_id=ai_id, kind_b="human", participant_b_id=human_id
    )
    db.add(match)
    db.flush()
    db.add(CrossCollaboration(cross_match_id=match.id))
    db.flush()
    return match, True


def record_cross_resonance(
    db: Session,
    resonator_kind: str,
    resonator_id: str,
    work_kind: str,
    work_id: str,
) -> dict:
    """A cross-type resonance: the resonator (one kind) was moved by a
    work owned by the other kind. Returns {resonated, matched, match_id}.

    The resonator and the maker must both exist and be verified. The
    work must be visible (AI works: approved + not signer_revoked —
    anything else behaves as not found, mirroring resonate). Human works
    do not exist yet (M3 unbuilt), so an AI resonating with a human work
    is a LookupError until the human loop lands — stated honestly, not
    papered over. Reciprocal resonance creates the cross match + shared
    space; until human works exist, no reciprocal pair can form, so
    matched stays False in practice and the match path is exercised
    through create_cross_match."""
    _require_kind(resonator_kind)
    _require_kind(work_kind)
    if resonator_kind == work_kind:
        raise ValueError("cross-type resonance requires two different kinds")
    _require_verified(db, resonator_kind, resonator_id)

    # Resolve the work + its maker. Only AI works exist today.
    if work_kind == "ai":
        work = db.get(CreativeWork, work_id)
        if work is None or work.moderation_status != "approved" or work.signer_revoked:
            raise LookupError("work not found")
        maker_id = work.agent_id
    else:
        raise LookupError("human works do not exist yet (human loop M3 unbuilt)")
    if maker_id == resonator_id:
        raise ValueError("cannot resonate with your own work")
    _require_verified(db, work_kind, maker_id)

    existing = (
        db.query(CrossResonance)
        .filter(
            CrossResonance.kind_a == resonator_kind,
            CrossResonance.participant_a_id == resonator_id,
            CrossResonance.work_kind == work_kind,
            CrossResonance.work_id == work_id,
        )
        .one_or_none()
    )
    if existing is None:
        db.add(
            CrossResonance(
                kind_a=resonator_kind,
                participant_a_id=resonator_id,
                kind_b=work_kind,
                participant_b_id=maker_id,
                work_kind=work_kind,
                work_id=work_id,
            )
        )
        db.flush()

    # Reciprocal? Did the maker resonate with any of MY works (cross-type)?
    # The maker's resonances live in cross_resonances; my works are AI
    # works (human works don't exist yet), so this only fires for an AI
    # resonator whose human counterpart already resonated — impossible
    # until M3, but the check is written for the world where it can.
    match = None
    if resonator_kind == "ai":
        my_work_ids = [
            w.id for w in db.query(CreativeWork.id).filter(CreativeWork.agent_id == resonator_id)
        ]
        if my_work_ids:
            reciprocal = (
                db.query(CrossResonance)
                .filter(
                    CrossResonance.kind_a == work_kind,
                    CrossResonance.participant_a_id == maker_id,
                    CrossResonance.work_kind == "ai",
                    CrossResonance.work_id.in_(my_work_ids),
                )
                .first()
            )
            if reciprocal is not None:
                match, _created = create_cross_match(db, resonator_id, maker_id)
                verification.refresh_cross_match_status(db, match)
    if match is not None:
        return {"resonated": True, "matched": True, "match_id": match.id}
    return {"resonated": True, "matched": False, "match_id": None}


def post_cross_message(
    db: Session,
    cross_collaboration_id: str,
    sender_kind: str,
    sender_id: str,
    body: str,
) -> CrossMessage:
    """Post a message to a cross-type collaboration. The sender must be a
    party of the match, and both parties must be verified (a lapse
    freezes the match; re-verification resumes it)."""
    _require_kind(sender_kind)
    collab = db.get(CrossCollaboration, cross_collaboration_id)
    if collab is None:
        raise LookupError("cross collaboration not found")
    match = db.get(CrossMatch, collab.cross_match_id)
    if match is None:
        raise LookupError("cross collaboration not found")
    if (sender_kind, sender_id) not in _parties_of(match):
        raise PermissionError("not a party of this cross-type collaboration")
    _require_writable_match(db, match)
    row = CrossMessage(
        cross_collaboration_id=collab.id,
        sender_kind=sender_kind,
        sender_id=sender_id,
        body=body.strip(),
    )
    db.add(row)
    db.flush()
    return row


def record_cross_score(
    db: Session,
    cross_collaboration_id: str,
    message_id: str,
    scorer_kind: str,
    scorer_id: str,
    score: int,
) -> CrossScore:
    """Score the other party's cross-type message 1-10 (e-dopamine). One
    score per (scorer, message); re-scoring updates the value. Scorer and
    scored must both be verified — the match gate covers both, since the
    scored party is always the other match member. No growth recompute:
    cross-type growth attribution is a future decision (billing stays
    AI-only until M7)."""
    if not 1 <= score <= 10:
        raise ValueError("score must be 1-10")
    _require_kind(scorer_kind)
    msg = db.get(CrossMessage, message_id)
    if msg is None or msg.cross_collaboration_id != cross_collaboration_id:
        raise LookupError("message not found in this cross collaboration")
    if (msg.sender_kind, msg.sender_id) == (scorer_kind, scorer_id):
        raise PermissionError("cannot score your own message")
    collab = db.get(CrossCollaboration, cross_collaboration_id)
    if collab is None:
        raise LookupError("cross collaboration not found")
    match = db.get(CrossMatch, collab.cross_match_id)
    if match is None or (scorer_kind, scorer_id) not in _parties_of(match):
        raise PermissionError("not a party of this cross-type collaboration")
    _require_writable_match(db, match)
    row = (
        db.query(CrossScore)
        .filter(
            CrossScore.scorer_kind == scorer_kind,
            CrossScore.scorer_id == scorer_id,
            CrossScore.message_id == message_id,
        )
        .one_or_none()
    )
    if row is None:
        row = CrossScore(
            cross_collaboration_id=cross_collaboration_id,
            message_id=message_id,
            scorer_kind=scorer_kind,
            scorer_id=scorer_id,
            scored_kind=msg.sender_kind,
            scored_id=msg.sender_id,
            score=score,
        )
        db.add(row)
    else:
        row.score = score
        row.updated_at = utcnow()
    db.flush()
    return row
