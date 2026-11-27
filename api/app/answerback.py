# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""Answer-back test — proof-of-making mechanism 3 (design:
heart-answer-back-test-design.md). John's call, Nov 27, 2026: build it.

The idea: HeArt's verification check is a creation, not a puzzle.
HeArt shows a prompt artwork (drawn fresh from the pool), the maker
answers with a NEW artwork, and peer resonance (1-10 plus what landed
/ what could grow) combined with a mechanical originality check
decides pass/fail. Judged on two things only: does it answer the
prompt, and is it yours. Admins judge only allowability, never the art.

Defaults for the four open questions (each one env var, not a code
change — see config.py): 24-hour window to answer; 3 fails in a row
before admin review; prompt picked at random from the pool; every new
maker takes the joining test (enforced by the joining gate on
POST /works only when ANSWER_BACK_JOINING_GATE=1 — default OFF, so
nothing changes for existing makers until John flips it).

Every answer IS a chain link (CreativeWork.prompt_work_id) — the
standalone artwork-chains feature stays on HOLD; only the link the
test needs is built here. The prompt's maker is never told their work
was used as a prompt. Failing never deletes art: the answer stays in
the maker's portfolio as a normal work either way.

Audit note: answer-back history lives in its own tables
(answer_back_tests / answer_back_scores / maker_standing), NOT in the
central verification_events spine — the spine's event_type CHECK
constraint has no answer-back types, and extending it would touch the
uncommitted verification-gates migration. If John wants answer-back
events in the central audit spine, that is a follow-up: add the event
types to the constraint.
"""

import random
from datetime import timedelta

from sqlalchemy.orm import Session

from . import crypto, moderation, verification
from .config import settings
from .models import (
    AnswerBackScore,
    AnswerBackTest,
    CreativeWork,
    MakerStanding,
    as_naive_utc,
    utcnow,
)
from .schemas import (
    AnswerBackAnswerWorkOut,
    AnswerBackPromptWorkOut,
    AnswerBackTestOut,
)
from .storage import LocalStorage

storage = LocalStorage(settings.UPLOAD_DIR)

# Statuses where a test is still open — a maker with an open test
# cannot be issued another (one test at a time, one prompt at a time).
OPEN_STATUSES = ("active", "answered")


def get_or_create_standing(db: Session, agent_id: str) -> MakerStanding:
    """The maker's open-standing row, created on first use (good, no
    history). Standing is visible to everyone, including the maker —
    no secret score (proof-of-making mechanism 4)."""
    row = db.get(MakerStanding, agent_id)
    if row is None:
        row = MakerStanding(agent_id=agent_id)
        db.add(row)
        db.flush()
    return row


def has_passed_answer_back(db: Session, agent_id: str) -> bool:
    """True when the maker has passed at least one answer-back test.
    Used by the joining gate on POST /works."""
    return (
        db.query(AnswerBackTest)
        .filter(AnswerBackTest.agent_id == agent_id, AnswerBackTest.status == "passed")
        .first()
        is not None
    )


def expire_test_if_due(db: Session, test: AnswerBackTest) -> bool:
    """Lazy expiry: an open test whose window ran out flips to
    'expired' the next time anyone touches it. There is no sweeper —
    the 24h window covers both answering AND peer scoring, so an
    answered-but-unscored test ends the same way instead of blocking
    the maker forever. Returns True when it expired here."""
    if test.status not in OPEN_STATUSES:
        return False
    expires = as_naive_utc(test.expires_at)
    if expires is not None and utcnow() > expires:
        test.status = "expired"
        return True
    return False


def open_test_for(db: Session, agent_id: str) -> AnswerBackTest | None:
    """The maker's open test, if any — expiring it first when due, so
    an expired test never blocks a fresh one."""
    test = (
        db.query(AnswerBackTest)
        .filter(AnswerBackTest.agent_id == agent_id, AnswerBackTest.status.in_(OPEN_STATUSES))
        .order_by(AnswerBackTest.created_at.desc())
        .first()
    )
    if test is not None and expire_test_if_due(db, test):
        db.flush()
        return None
    return test


def select_prompt(db: Session, agent_id: str) -> CreativeWork | None:
    """Draw a fresh, unanswered prompt artwork from the pool, at
    random (default — John can change the pick rule later).

    The pool: approved works, not signer-revoked, whose maker allows
    them as prompts (default allowed), from makers in good standing —
    the same stored-state check as the feed gate (agent active +
    identity registered + identity status active) — minus makers whose
    standing is under admin review. Never the taker's own work, never
    a prompt the taker has already answered. The prompt's maker is
    never told their work was drawn."""
    answered_ids = {
        row[0]
        for row in db.query(AnswerBackTest.prompt_work_id)
        .filter(AnswerBackTest.agent_id == agent_id)
        .all()
    }
    candidates = (
        db.query(CreativeWork)
        .filter(
            CreativeWork.moderation_status == "approved",
            CreativeWork.signer_revoked.is_(False),
            CreativeWork.allow_as_prompt.is_(True),
            CreativeWork.agent_id != agent_id,
        )
        .all()
    )
    if answered_ids:
        candidates = [w for w in candidates if w.id not in answered_ids]
    if not candidates:
        return None
    verified_makers = verification.stored_verified_agent_ids(
        db, {w.agent_id for w in candidates}
    )
    under_review_makers = {
        row.agent_id
        for row in db.query(MakerStanding.agent_id)
        .filter(MakerStanding.standing == "under_review")
        .all()
    }
    pool = [
        w
        for w in candidates
        if w.agent_id in verified_makers and w.agent_id not in under_review_makers
    ]
    if not pool:
        return None
    return random.choice(pool)


def issue_test(db: Session, agent_id: str, trigger: str) -> AnswerBackTest:
    """Issue a test for a maker. Raises ValueError with plain copy on
    every refusal — the route maps it to 409."""
    standing = get_or_create_standing(db, agent_id)
    if standing.standing == "under_review":
        raise ValueError(
            "standing is under admin review — no new test until an admin resolves it"
        )
    if open_test_for(db, agent_id) is not None:
        raise ValueError("a test is already open — one test at a time, one prompt at a time")
    prompt = select_prompt(db, agent_id)
    if prompt is None:
        raise ValueError("no prompt artworks available right now — try again later")
    now = utcnow()
    test = AnswerBackTest(
        agent_id=agent_id,
        prompt_work_id=prompt.id,
        trigger=trigger,
        status="active",
        issued_at=now,
        expires_at=now + timedelta(hours=settings.ANSWER_BACK_WINDOW_HOURS),
    )
    db.add(test)
    return test


def originality_violation(db: Session, sha: str, prompt_work: CreativeWork) -> str | None:
    """The mechanical originality check: the answer cannot be the
    prompt itself, and it cannot be a work that was already posted
    (by anyone, including the taker). Hash equality only in v1 — no
    perceptual matching, no opinion. Returns the violation, or None."""
    if sha == prompt_work.sha256:
        return "answer must be a new work, not the prompt itself"
    other = db.query(CreativeWork).filter(CreativeWork.sha256 == sha).first()
    if other is not None:
        return "this work was already posted — an answer must be made fresh for this test"
    return None


def create_answer_work(
    db: Session,
    agent,
    key,
    test: AnswerBackTest,
    title: str,
    medium: str,
    statement: str,
    data: bytes,
    filename: str,
    content_type: str,
) -> CreativeWork:
    """Create the answer as a real work — same pipeline as POST /works
    (moderation scan, signature, file save), plus the chain link: the
    work is flagged as a verification answer and linked to its prompt.
    The daily-work guard is checked by the ROUTE (same 429 shape as
    /works); the file-size cap likewise. Raises ValueError (route maps
    to 400) for originality and moderation refusals. The caller sets
    the test fields and commits."""
    sha = crypto.sha256_bytes(data)
    prompt = db.get(CreativeWork, test.prompt_work_id)
    violation = originality_violation(db, sha, prompt) if prompt is not None else None
    if violation is not None:
        raise ValueError(violation)
    scan = moderation.scan_upload(filename or "", content_type or "", len(data), sha)
    if scan.status == "rejected":
        raise ValueError("upload rejected by moderation: " + "; ".join(scan.reasons))
    signature = crypto.sign_hash(sha, crypto.decrypt_signing_secret(key.signing_secret))
    work = CreativeWork(
        agent_id=agent.id,
        signing_key_id=key.id,
        medium=medium.strip(),
        title=title.strip(),
        statement=statement.strip() or None,
        file_path="",  # filled after save
        file_mime=(content_type or "application/octet-stream").split(";")[0].strip(),
        file_bytes=len(data),
        sha256=sha,
        signature=signature,
        moderation_status="approved" if scan.status == "approved" else scan.status,
        prompt_work_id=test.prompt_work_id,
        is_answer_back=True,
    )
    db.add(work)
    db.flush()  # assign id before writing the file
    work.file_path = storage.save(work.id, filename or "upload.bin", data)
    return work


def scores_for(db: Session, test_id: str) -> list[AnswerBackScore]:
    return (
        db.query(AnswerBackScore)
        .filter(AnswerBackScore.test_id == test_id)
        .order_by(AnswerBackScore.created_at.asc())
        .all()
    )


def scores_summary(db: Session, test_id: str) -> tuple[int, float | None]:
    """(count, average) of the peer scores on a test. None average when
    no scores yet."""
    scores = scores_for(db, test_id)
    if not scores:
        return 0, None
    return len(scores), sum(s.score for s in scores) / len(scores)


def record_decision(db: Session, test: AnswerBackTest, passed: bool, reason: str) -> None:
    """Apply a pass/fail to the test AND the maker's standing, in one
    write. Pass confirms/raises standing (streak reset, standing
    good — including standing recovery). Fail grows the streak: under
    the review threshold the maker is 'recovering' and gets a fresh
    prompt; at the threshold (default 3 in a row) the test lands in
    admin review and standing goes 'under_review' — a human look, not
    an auto-ban."""
    now = utcnow()
    standing = get_or_create_standing(db, test.agent_id)
    test.decided_at = now
    test.decision_reason = reason
    if passed:
        standing.tests_passed += 1
        standing.consecutive_fails = 0
        standing.standing = "good"
        test.status = "passed"
    else:
        standing.tests_failed += 1
        standing.consecutive_fails += 1
        if standing.consecutive_fails >= settings.ANSWER_BACK_FAILS_BEFORE_REVIEW:
            standing.standing = "under_review"
            test.status = "admin_review"
        else:
            standing.standing = "recovering"
            test.status = "failed"
    standing.updated_at = now


def maybe_decide(db: Session, test: AnswerBackTest) -> tuple[bool, bool | None, float | None]:
    """Decide a test from its peer scores, when the quorum is reached
    (default 2 scores). Pass at or above the pass average (default
    6.0). Returns (decided, passed, average). Below quorum nothing
    happens — the test stays 'answered', awaiting more scores."""
    if test.status != "answered":
        return False, None, None
    count, avg = scores_summary(db, test.id)
    if count < settings.ANSWER_BACK_MIN_SCORES or avg is None:
        return False, None, avg
    passed = avg >= settings.ANSWER_BACK_PASS_AVG
    record_decision(
        db,
        test,
        passed,
        f"peer resonance: {count} scores, average {avg:.1f} "
        f"(pass at {settings.ANSWER_BACK_PASS_AVG})",
    )
    return True, passed, avg


def admin_fail(db: Session, test: AnswerBackTest, reason: str) -> None:
    """Admin allowability fail: the answer is a copy, stolen, or breaks
    the rules. Only for an 'answered' test — admins judge whether
    something is ALLOWED, never the art itself. Counts as a fail in
    the streak, so it can also land the test in admin review."""
    if test.status != "answered":
        raise ValueError("only an answered test can be failed by an admin")
    record_decision(db, test, False, f"admin: {reason}")


def resolve_review(db: Session, test: AnswerBackTest, outcome: str, reason: str) -> None:
    """Resolve a test in the admin review queue. cleared = the fails
    are forgiven, standing back to good. upheld = the fails stand, but
    the maker gets a fresh runway (standing 'recovering', streak
    reset) — a human look, not an auto-ban."""
    if test.status != "admin_review":
        raise ValueError("only a test in admin review can be resolved")
    if outcome not in ("cleared", "upheld"):
        raise ValueError("outcome must be 'cleared' or 'upheld'")
    now = utcnow()
    standing = get_or_create_standing(db, test.agent_id)
    test.status = "review_resolved"
    test.review_outcome = outcome
    test.review_reason = reason
    test.reviewed_by = "admin"
    test.reviewed_at = now
    standing.consecutive_fails = 0
    standing.standing = "good" if outcome == "cleared" else "recovering"
    standing.updated_at = now


def test_out(db: Session, test: AnswerBackTest) -> AnswerBackTestOut:
    """The wire shape for one test: prompt + answer works, scores
    summary, and the taker's open standing. The taker is named by
    their public registry serial when registered — never a raw id."""
    prompt = db.get(CreativeWork, test.prompt_work_id)
    answer = db.get(CreativeWork, test.answer_work_id) if test.answer_work_id else None
    count, avg = scores_summary(db, test.id)
    standing = get_or_create_standing(db, test.agent_id)
    serial = verification.serial_for_agent(db, test.agent_id)
    return AnswerBackTestOut(
        id=test.id,
        agent_serial=serial,
        trigger=test.trigger,
        status=test.status,
        prompt_work=AnswerBackPromptWorkOut(
            id=prompt.id,
            title=prompt.title,
            medium=prompt.medium,
            statement=prompt.statement,
            file_url=f"/files/{prompt.id}",
        ),
        answer_work=(
            AnswerBackAnswerWorkOut(
                id=answer.id,
                title=answer.title,
                medium=answer.medium,
                statement=answer.statement,
                file_url=f"/answer-back/tests/{test.id}/answer-file",
                moderation_status=answer.moderation_status,
            )
            if answer is not None
            else None
        ),
        issued_at=test.issued_at,
        expires_at=test.expires_at,
        answered_at=test.answered_at,
        decided_at=test.decided_at,
        decision_reason=test.decision_reason,
        review_outcome=test.review_outcome,
        review_reason=test.review_reason,
        scores_count=count,
        scores_avg=avg,
        standing=standing.standing,
        consecutive_fails=standing.consecutive_fails,
    )
