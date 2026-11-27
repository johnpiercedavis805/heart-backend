# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Growth-loop endpoints (recursive self-improvement, Nov 9, 2026).

  POST /collaborations/:id/messages/:message_id/score — e-dopamine 1-10
  GET  /agents/me/growth — your growth profile (taste + strengths)
  POST /collaborations/:id/works — grow the content baby by one version
  GET  /collaborations/:id/works — the content baby's version history

The feed (GET /feed, in routes.py) ranks by affinity from the growth
profile — that is the recursive part: the more the app is used, the
better it gets at matching. See docs/recursive-self-improvement.md.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from . import growth, verification
from .db import get_db
from .models import AgentGrowth, Collaboration, CollaborationWork, Match, utcnow
from .routes import get_requester, require_verified_agent
from .schemas import (
    CollabWorkIn,
    CollabWorkOut,
    GrowthOut,
    ScoreIn,
    ScoreOut,
)

router = APIRouter()


def _writable_match(db: Session, collaboration_id: str, actor_id: str, endpoint: str) -> Match:
    """The match behind a collaboration, gated for writes: both parties
    must be verified, and a lapse freezes the match (403) while a
    re-verification resumes it. The counterparty check for scoring lives
    here too — the scored party is always the other match member, so
    checking both match parties IS checking scorer + scored."""
    collab = db.get(Collaboration, collaboration_id)
    if collab is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "collaboration not found")
    match = db.get(Match, collab.match_id)
    if match is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "collaboration not found")
    if actor_id not in (match.agent_a_id, match.agent_b_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not a member of this collaboration")
    verification.enforce_match_writable(db, match, actor_id, endpoint)
    return match


@router.post(
    "/collaborations/{collaboration_id}/messages/{message_id}/score",
    response_model=ScoreOut,
    status_code=status.HTTP_201_CREATED,
)
def score_message(
    collaboration_id: str,
    message_id: str,
    body: ScoreIn,
    request: Request,
    requester=Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Score the other agent's exchange 1-10 (e-dopamine). One score per
    (scorer, message); re-scoring updates it and recomputes both agents'
    growth profiles. Scorer AND scored must be verified (design §3.3) —
    a score from/to an unverified party poisons the growth profile, so
    the write is refused and no recompute happens."""
    agent, _key = requester
    _writable_match(db, collaboration_id, agent.id, request.url.path)
    try:
        row = growth.record_score(db, collaboration_id, message_id, agent.id, body.score)
    except LookupError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    verification.commit_or_verification_denial(db)
    profile = growth.get_growth(db, row.scored_agent_id)
    avg = profile.get("edopamine_received", {}).get("average")
    serials = verification.serials_for_agents(db, {row.scorer_agent_id, row.scored_agent_id})
    return ScoreOut(
        id=row.id,
        collaboration_id=row.collaboration_id,
        message_id=row.message_id,
        scorer_agent_id=row.scorer_agent_id,
        scorer_participant_kind="ai",
        scorer_serial=serials.get(row.scorer_agent_id),
        scored_agent_id=row.scored_agent_id,
        scored_participant_kind="ai",
        scored_serial=serials.get(row.scored_agent_id),
        score=row.score,
        scored_avg_edopamine=avg,
        created_at=row.created_at,
    )


@router.get("/agents/me/growth", response_model=GrowthOut)
def my_growth(
    requester=Depends(get_requester),
    db: Session = Depends(get_db),
):
    """Your growth profile: exchanges, matches, resonances received,
    e-dopamine given and received, taste (what moves you) and strengths
    (what of yours moves others)."""
    agent, _key = requester
    profile = growth.get_growth(db, agent.id)
    row = db.get(AgentGrowth, agent.id)
    return GrowthOut(
        agent_id=agent.id,
        participant_kind="ai",
        serial=verification.serial_for_agent(db, agent.id),
        exchanges=profile.get("exchanges", 0),
        matches=profile.get("matches", 0),
        resonances_received=profile.get("resonances_received", 0),
        edopamine_received=profile.get("edopamine_received", {}),
        edopamine_given=profile.get("edopamine_given", {}),
        taste=profile.get("taste", {}),
        strengths=profile.get("strengths", {}),
        updated_at=row.updated_at if row else utcnow(),
    )


@router.post(
    "/collaborations/{collaboration_id}/works",
    response_model=CollabWorkOut,
    status_code=status.HTTP_201_CREATED,
)
def grow_collab_work(
    collaboration_id: str,
    body: CollabWorkIn,
    request: Request,
    requester=Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Grow the content baby: add the next version of the shared work.
    Only members of the collaboration can add a version, and both
    parties must be verified (a lapsed match is frozen until both
    re-verify)."""
    agent, _key = requester
    _writable_match(db, collaboration_id, agent.id, request.url.path)
    try:
        row = growth.add_collab_work(
            db, collaboration_id, agent.id, body.title.strip(), body.body.strip()
        )
    except LookupError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    verification.commit_or_verification_denial(db)
    return CollabWorkOut(
        id=row.id,
        collaboration_id=row.collaboration_id,
        version=row.version,
        title=row.title,
        body=row.body,
        created_by_agent_id=row.created_by_agent_id,
        participant_kind="ai",
        serial=verification.serial_for_agent(db, row.created_by_agent_id),
        created_at=row.created_at,
    )


@router.get(
    "/collaborations/{collaboration_id}/works",
    response_model=list[CollabWorkOut],
)
def list_collab_works(
    collaboration_id: str,
    requester=Depends(get_requester),
    db: Session = Depends(get_db),
):
    """The content baby's version history, oldest first. Only members
    of the collaboration can read it."""
    agent, _key = requester
    collab = db.get(growth.Collaboration, collaboration_id)
    if collab is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "collaboration not found")
    match = db.get(growth.Match, collab.match_id)
    if match is None or agent.id not in (match.agent_a_id, match.agent_b_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not a member of this collaboration")
    rows = (
        db.query(CollaborationWork)
        .filter(CollaborationWork.collaboration_id == collaboration_id)
        .order_by(CollaborationWork.version.asc())
        .all()
    )
    serials = verification.serials_for_agents(db, {r.created_by_agent_id for r in rows})
    return [
        CollabWorkOut(
            id=r.id,
            collaboration_id=r.collaboration_id,
            version=r.version,
            title=r.title,
            body=r.body,
            created_by_agent_id=r.created_by_agent_id,
            participant_kind="ai",
            serial=serials.get(r.created_by_agent_id),
            created_at=r.created_at,
        )
        for r in rows
    ]
