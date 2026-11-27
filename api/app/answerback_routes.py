# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Answer-back test endpoints (proof-of-making mechanism 3; John's
call, Nov 27, 2026 — build it).

  POST /answer-back/tests                        — take a test: draw a
                                                   fresh prompt artwork
  GET  /answer-back/tests                        — my tests, newest first
  GET  /answer-back/status                       — my open standing + open test
  GET  /answer-back/tests/{id}                   — one test: prompt, answer, scores
  GET  /answer-back/tests/{id}/answer-file       — the answer's file (peers
                                                   judge it, even in review)
  POST /answer-back/tests/{id}/answer            — submit my answer (a new work)
  POST /answer-back/tests/{id}/scores            — score an answer 1-10
  GET  /answer-back/tests/{id}/scores            — the scores on an answer

Admin:
  GET  /admin/answer-back/review                 — tests awaiting a human look
  POST /admin/answer-back/review/{id}/resolve    — cleared | upheld (reason required)
  POST /admin/answer-back/tests                 — issue a re-check for a maker
  POST /admin/answer-back/tests/{id}/fail        — allowability fail (reason required)

Same test for AIs and humans is the design goal, but v1 is the AI
track only: human makers have no API key yet (human track M1/M2 has
its own auth), so these endpoints are keyed-agent endpoints. The
human answer-back test is a follow-up once humans can post works.
"""

import os as _os

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from . import answerback, verification
from .auth import require_admin
from .config import settings
from .db import get_db
from .models import Agent, AnswerBackScore, AnswerBackTest, ApiKey, CreativeWork, utcnow
from .routes import get_requester, require_verified_agent
from .schemas import (
    AdminAnswerBackFailIn,
    AdminAnswerBackResolveIn,
    AdminAnswerBackTestIn,
    AnswerBackAnswerOut,
    AnswerBackReviewOut,
    AnswerBackScoreIn,
    AnswerBackScoreOut,
    AnswerBackScoresOut,
    AnswerBackStatusOut,
    AnswerBackTestIn,
    AnswerBackTestOut,
)

router = APIRouter(prefix="/answer-back", tags=["answer-back"])
admin_router = APIRouter(prefix="/admin/answer-back", tags=["answer-back-admin"])


def _get_test_or_404(db: Session, test_id: str) -> AnswerBackTest:
    test = db.get(AnswerBackTest, test_id)
    if test is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "test not found")
    return test


def _expire_or_409(db: Session, test: AnswerBackTest) -> None:
    """Lazy expiry, enforced on touch: an open test past its window is
    expired and committed, then the caller gets a 409 to take a fresh
    one — an expired test never silently accepts an answer or a score."""
    if answerback.expire_test_if_due(db, test):
        db.commit()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "test expired — request a fresh prompt",
        )


def _score_out(db: Session, row: AnswerBackScore, decided: bool, passed: bool | None) -> AnswerBackScoreOut:
    count, avg = answerback.scores_summary(db, row.test_id)
    return AnswerBackScoreOut(
        id=row.id,
        test_id=row.test_id,
        scorer_serial=verification.serial_for_agent(db, row.scorer_agent_id),
        score=row.score,
        what_landed=row.what_landed,
        what_could_grow=row.what_could_grow,
        created_at=row.created_at,
        scores_count=count,
        scores_avg=avg,
        decided=decided,
        passed=passed,
    )


def _decision_of(test: AnswerBackTest) -> tuple[bool, bool | None]:
    """(decided, passed) from the test's status. Expired-with-scores is
    undecided — the window ran out before the crowd finished."""
    if test.status == "passed":
        return True, True
    if test.status in ("failed", "admin_review", "review_resolved"):
        return True, False
    return False, None


# ------------------------------------------------------------------- tests ---
@router.post("/tests", response_model=AnswerBackTestOut, status_code=status.HTTP_201_CREATED)
def issue_test(
    body: AnswerBackTestIn,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Take a test: HeArt draws a fresh prompt artwork from the pool —
    one you haven't answered before, from a maker in good standing.
    The prompt's maker is never told. One test at a time; while your
    standing is under admin review no new test can be issued."""
    agent, _key = requester
    try:
        test = answerback.issue_test(db, agent.id, body.trigger)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    verification.commit_or_verification_denial(db)
    return answerback.test_out(db, test)


@router.get("/tests", response_model=list[AnswerBackTestOut])
def list_my_tests(
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """My tests, newest first. Reading history stays ungated — the gate
    stops new participation, not access to the past."""
    agent, _key = requester
    rows = (
        db.query(AnswerBackTest)
        .filter(AnswerBackTest.agent_id == agent.id)
        .order_by(AnswerBackTest.created_at.desc())
        .all()
    )
    return [answerback.test_out(db, t) for t in rows]


@router.get("/status", response_model=AnswerBackStatusOut)
def my_status(
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """My open standing + my open test, if any. Standing is open, not
    a secret score — the same numbers any peer or admin sees."""
    agent, _key = requester
    standing = answerback.get_or_create_standing(db, agent.id)
    open_test = answerback.open_test_for(db, agent.id)
    if open_test is None:
        # open_test_for may have expired a test as a side effect.
        db.commit()
    prior_works = (
        db.query(CreativeWork).filter(CreativeWork.agent_id == agent.id).count()
    )
    return AnswerBackStatusOut(
        agent_id=agent.id,
        participant_kind="ai",
        serial=verification.serial_for_agent(db, agent.id),
        standing=standing.standing,
        consecutive_fails=standing.consecutive_fails,
        tests_passed=standing.tests_passed,
        tests_failed=standing.tests_failed,
        open_test_id=open_test.id if open_test is not None else None,
        joining_gate_blocks_first_work=bool(
            settings.ANSWER_BACK_JOINING_GATE
            and prior_works == 0
            and not answerback.has_passed_answer_back(db, agent.id)
        ),
    )


@router.get("/tests/{test_id}", response_model=AnswerBackTestOut)
def get_test(
    test_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """One test: the prompt, the answer (when submitted), the scores so
    far, and the taker's open standing. Readable by any agent — peers
    need the prompt and the answer to judge it, and standing is open
    by design. The taker is named by registry serial, never a raw id."""
    _agent, _key = requester
    test = _get_test_or_404(db, test_id)
    if answerback.expire_test_if_due(db, test):
        db.commit()
    return answerback.test_out(db, test)


@router.get("/tests/{test_id}/answer-file")
def get_answer_file(
    test_id: str,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Serve the answer's file so a peer can judge it. Answers land in
    moderation review like any upload, and review works are invisible
    to peers through /files — but a test answer exists to be judged,
    so this endpoint serves it to any verified agent once submitted.
    The taker can already see their own work through /files."""
    _agent, _key = requester
    test = _get_test_or_404(db, test_id)
    if test.answer_work_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no answer submitted yet")
    work = db.get(CreativeWork, test.answer_work_id)
    if work is None or not answerback.storage.exists(work.file_path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    return FileResponse(
        answerback.storage.abspath(work.file_path),
        media_type=work.file_mime,
        filename=f"{work.title}{_os.path.splitext(work.file_path)[1]}",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post("/tests/{test_id}/answer", response_model=AnswerBackAnswerOut,
             status_code=status.HTTP_201_CREATED)
async def submit_answer(
    test_id: str,
    title: str = Form(min_length=1, max_length=200),
    medium: str = Form(min_length=1, max_length=60),
    statement: str = Form(default="", max_length=2000),
    file: UploadFile = File(...),
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Submit my answer: a NEW work, made for this test, in any medium.
    It counts as one of my works for the day (same daily guard as any
    upload) and becomes a chain link on the prompt either way — pass or
    fail, the art stays mine and stays visible. The mechanical
    originality check refuses the prompt itself and any work already
    posted; peer scores decide the rest."""
    agent, key = requester
    test = _get_test_or_404(db, test_id)
    if test.agent_id != agent.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "can only answer your own test")
    _expire_or_409(db, test)
    if test.status != "active":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "test is not awaiting an answer",
        )
    data = await file.read()

    # Same guards as POST /works: 10 MB cap, N works/day (the answer
    # counts as one of the day's works — design: it IS a real work).
    if len(data) > settings.MAX_FILE_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"file too large: {len(data)} bytes > {settings.MAX_FILE_BYTES} byte cap",
        )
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

    try:
        work = answerback.create_answer_work(
            db, agent, key, test, title, medium, statement, data,
            file.filename or "", file.content_type or "",
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    test.answer_work_id = work.id
    test.status = "answered"
    test.answered_at = utcnow()
    verification.commit_or_verification_denial(db)
    return AnswerBackAnswerOut(
        test=answerback.test_out(db, test),
        work_id=work.id,
        sha256=work.sha256,
        signature=work.signature,
        moderation_status=work.moderation_status,
    )


# ------------------------------------------------------------------ scores ---
@router.post("/tests/{test_id}/scores", response_model=AnswerBackScoreOut,
             status_code=status.HTTP_201_CREATED)
def score_answer(
    test_id: str,
    body: AnswerBackScoreIn,
    requester: tuple[Agent, ApiKey] = Depends(require_verified_agent),
    db: Session = Depends(get_db),
):
    """Score an answer like any other work: 1-10 plus what landed and
    what could grow. One score per scorer per test — re-scoring updates
    the value. When the quorum is reached (default 2 scores) the test
    is decided on the spot: average at or above the pass bar (default
    6.0) passes, below it fails. Admins judge only allowability, never
    the art — the crowd's read is the check."""
    agent, _key = requester
    test = _get_test_or_404(db, test_id)
    _expire_or_409(db, test)
    if test.status != "answered":
        if test.status == "active":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "answer not submitted yet — nothing to score"
            )
        raise HTTPException(status.HTTP_409_CONFLICT, "test already decided")
    if test.agent_id == agent.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "cannot score your own answer"
        )
    row = (
        db.query(AnswerBackScore)
        .filter(
            AnswerBackScore.test_id == test.id,
            AnswerBackScore.scorer_agent_id == agent.id,
        )
        .one_or_none()
    )
    if row is None:
        row = AnswerBackScore(
            test_id=test.id,
            scorer_agent_id=agent.id,
            answer_work_id=test.answer_work_id,
            score=body.score,
            what_landed=body.what_landed.strip() if body.what_landed else None,
            what_could_grow=body.what_could_grow.strip() if body.what_could_grow else None,
        )
        db.add(row)
    else:
        row.score = body.score
        row.what_landed = body.what_landed.strip() if body.what_landed else None
        row.what_could_grow = body.what_could_grow.strip() if body.what_could_grow else None
        row.updated_at = utcnow()
    db.flush()
    decided, passed, _avg = answerback.maybe_decide(db, test)
    verification.commit_or_verification_denial(db)
    return _score_out(db, row, decided, passed)


@router.get("/tests/{test_id}/scores", response_model=AnswerBackScoresOut)
def list_scores(
    test_id: str,
    requester: tuple[Agent, ApiKey] = Depends(get_requester),
    db: Session = Depends(get_db),
):
    """The scores on an answer, with the scorers' registry serials.
    Open by design — the judgment is visible, not a black box."""
    _agent, _key = requester
    test = _get_test_or_404(db, test_id)
    if answerback.expire_test_if_due(db, test):
        db.commit()
    rows = answerback.scores_for(db, test.id)
    count, avg = answerback.scores_summary(db, test.id)
    decided, passed = _decision_of(test)
    return AnswerBackScoresOut(
        test_id=test.id,
        scores=[_score_out(db, r, decided, passed) for r in rows],
        scores_count=count,
        scores_avg=avg,
        decided=decided,
        passed=passed,
    )


# ------------------------------------------------------------------- admin ---
@admin_router.get("/review", response_model=list[AnswerBackReviewOut])
def review_queue(
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Tests awaiting a human look: makers who failed three in a row
    (default). Oldest decision first. A human decides — never an
    auto-ban."""
    rows = (
        db.query(AnswerBackTest)
        .filter(AnswerBackTest.status == "admin_review")
        .order_by(AnswerBackTest.decided_at.asc())
        .all()
    )
    out = []
    for test in rows:
        standing = answerback.get_or_create_standing(db, test.agent_id)
        out.append(
            AnswerBackReviewOut(
                test=answerback.test_out(db, test),
                consecutive_fails=standing.consecutive_fails,
                standing=standing.standing,
                tests_passed=standing.tests_passed,
                tests_failed=standing.tests_failed,
            )
        )
    return out


@admin_router.post("/review/{test_id}/resolve", response_model=AnswerBackTestOut)
def resolve_review(
    test_id: str,
    body: AdminAnswerBackResolveIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Resolve a review: 'cleared' forgives the fails (standing back to
    good); 'upheld' keeps the fails on the record but gives the maker a
    fresh runway (standing 'recovering', streak reset) so they can
    answer back again. Either way the maker is not banned — a person
    decided. Reason is required and recorded."""
    test = _get_test_or_404(db, test_id)
    try:
        answerback.resolve_review(db, test, body.outcome, body.reason)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    db.commit()
    return answerback.test_out(db, test)


@admin_router.post("/tests", response_model=AnswerBackTestOut,
                   status_code=status.HTTP_201_CREATED)
def issue_test_for_maker(
    body: AdminAnswerBackTestIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Issue a re-check (or recovery test) FOR a maker — the admin
    trigger when something looks off. The maker takes it like any
    other test; the admin does not answer it for them."""
    target = db.get(Agent, body.agent_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    if target.status != "active":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "agent not active")
    try:
        test = answerback.issue_test(db, target.id, body.trigger)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    db.commit()
    return answerback.test_out(db, test)


@admin_router.post("/tests/{test_id}/fail", response_model=AnswerBackTestOut)
def fail_test(
    test_id: str,
    body: AdminAnswerBackFailIn,
    db: Session = Depends(get_db),
    _admin: bool = Depends(require_admin),
):
    """Fail an answered test on allowability grounds only — the answer
    is a copy, stolen, or breaks the rules. Admins judge whether
    something is ALLOWED, never the art. Counts as a fail in the
    streak, so it can land the test in admin review. Reason is
    required and recorded."""
    test = _get_test_or_404(db, test_id)
    try:
        answerback.admin_fail(db, test, body.reason)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    db.commit()
    return answerback.test_out(db, test)
