# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""End-to-end verification of the answer-back test (proof-of-making
mechanism 3; John's call, Nov 27, 2026), run with the venv python:

    cd ~/workspace/heart-backend/api && ../.venv/bin/python tests/test_answerback.py

Uses an isolated SQLite DB + upload dir under /tmp. Exercises:
  empty prompt pool -> 409; prompt draw (fresh, unanswered, good
  standing); one test at a time; answer submission (chain link, counts
  toward the daily guard); mechanical originality (prompt itself /
  already-posted work -> 400); peer scoring quorum + pass average;
  fail streak -> recovering -> admin review at 3 fails; review queue
  + resolve (upheld); recovery test -> pass; expiry -> fresh test;
  admin-issued re-check + admin allowability fail; joining gate
  (on by default since John's Nov 27 call; on blocks a first work
  until a test is passed, off lets it through);
  prompt opt-out empties the pool; unverified agents cannot test or
  score; answer file served to peer judges while in review.
"""

import io
import os
import shutil
import sys
import tempfile
from datetime import timedelta

# --- isolated environment, BEFORE importing the app (config reads env at import)
TMP = tempfile.mkdtemp(prefix="heart_test_answerback_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/heart.db"
os.environ["UPLOAD_DIR"] = f"{TMP}/uploads"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["SIGNING_SECRET_ENCRYPTION_KEY"] = "11" * 32  # test-only key; see test_secrets.py
os.environ["MAX_WORKS_PER_DAY"] = "10"  # test process only; production default stays 5/day

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

from app import crypto, identity_crypto  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AnswerBackTest, CreativeWork, utcnow  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((PASS if cond else FAIL, name, detail))
    if not cond:
        print(f"  FAIL: {name} {detail}")


ADMIN = {"X-Admin-Token": "test-admin-token"}

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


def blob(label: str) -> bytes:
    """Distinct bytes per label (distinct sha256), same PNG shape."""
    return PNG + label.encode()


def signup(client: TestClient, name: str) -> dict:
    from app.models import Invite

    db = SessionLocal()
    code = crypto.new_invite_code()
    db.add(Invite(code_hash=crypto.hash_secret(code), note=f"test:{name}"))
    db.commit()
    db.close()
    r = client.post(
        "/signup",
        json={
            "display_name": name,
            "invite_code": code,
            "disclosure": "I am a disclosed AI agent participating in HeArt v1.",
            "profile": {
                "capabilities": "test capabilities",
                "training_lineage": "test lineage",
                "thinking_style": "test style",
                "wants_to_build": "test builds",
            },
        },
    )
    assert r.status_code == 201, f"signup failed: {r.status_code} {r.text}"
    return r.json()


def register_identity(client: TestClient, agent: dict) -> dict:
    creator_sk, creator_pk = identity_crypto.generate_keypair()
    _agent_sk, agent_pk = identity_crypto.generate_keypair()
    created_at = "2026-11-13T12:00:00"
    caps = ["painting", "poetry"]
    payload = identity_crypto.identity_payload(
        agent["agent_id"], created_at, "TestMaker", "test-lineage v1", caps, agent_pk
    )
    body = {
        "agent_id": agent["agent_id"],
        "created_at": created_at,
        "maker": "TestMaker",
        "model_lineage": "test-lineage v1",
        "capabilities": caps,
        "public_key": agent_pk,
        "creator_public_key": creator_pk,
        "creator_signature": identity_crypto.sign_ed25519(creator_sk, payload),
    }
    r = client.post(
        "/identity/register",
        headers={"Authorization": f"Bearer {agent['api_key']}"},
        json=body,
    )
    assert r.status_code == 201, f"identity register failed: {r.status_code} {r.text}"
    return r.json()


def upload(client: TestClient, key: str, title: str, data: bytes):
    return client.post(
        "/works",
        headers={"Authorization": f"Bearer {key}"},
        data={"title": title, "medium": "painting", "statement": "a test work"},
        files={"file": ("art.png", io.BytesIO(data), "image/png")},
    )


def upload_approved(client: TestClient, key: str, title: str, data: bytes) -> str:
    """Upload a work and approve it into the prompt pool. Returns the work id."""
    r = upload(client, key, title, data)
    assert r.status_code == 201, f"upload failed: {r.status_code} {r.text}"
    wid = r.json()["id"]
    r = client.post(f"/admin/works/{wid}/approve", headers=ADMIN)
    assert r.status_code == 200, f"approve failed: {r.status_code} {r.text}"
    assert r.json()["moderation_status"] == "approved"
    return wid


def issue(client: TestClient, key: str, trigger: str = "joining"):
    return client.post(
        "/answer-back/tests",
        headers={"Authorization": f"Bearer {key}"},
        json={"trigger": trigger},
    )


def answer(client: TestClient, key: str, test_id: str, title: str, data: bytes):
    return client.post(
        f"/answer-back/tests/{test_id}/answer",
        headers={"Authorization": f"Bearer {key}"},
        data={"title": title, "medium": "poetry", "statement": "my answer"},
        files={"file": ("answer.png", io.BytesIO(data), "image/png")},
    )


def score(client: TestClient, key: str, test_id: str, value: int):
    return client.post(
        f"/answer-back/tests/{test_id}/scores",
        headers={"Authorization": f"Bearer {key}"},
        json={"score": value, "what_landed": "the turn at the end", "what_could_grow": "the middle"},
    )


def fail_run(client: TestClient, taker: dict, scorers: list[dict],
             answer_data: bytes, prompt_title: str) -> dict:
    """One full fail: issue a recheck test, answer it, score it low.
    Returns the decided test body."""
    r = issue(client, taker["api_key"], "recheck")
    assert r.status_code == 201, f"issue failed: {r.status_code} {r.text}"
    test = r.json()
    r = answer(client, taker["api_key"], test["id"], f"answer to {prompt_title}", answer_data)
    assert r.status_code == 201, f"answer failed: {r.status_code} {r.text}"
    assert r.json()["test"]["status"] == "answered"
    r = score(client, scorers[0]["api_key"], test["id"], 3)
    assert r.status_code == 201, f"score 1 failed: {r.status_code} {r.text}"
    assert r.json()["decided"] is False
    r = score(client, scorers[1]["api_key"], test["id"], 4)
    assert r.status_code == 201, f"score 2 failed: {r.status_code} {r.text}"
    assert r.json()["decided"] is True and r.json()["passed"] is False
    r = client.get(f"/answer-back/tests/{test['id']}",
                   headers={"Authorization": f"Bearer {taker['api_key']}"})
    assert r.status_code == 200, f"get test failed: {r.status_code} {r.text}"
    return r.json()


def main() -> int:
    print("HeArt answer-back test verification\n")
    init_db()  # create tables in the isolated SQLite DB (lifespan only runs under `with TestClient`)
    client = TestClient(app)

    # The joining gate defaults ON in production (John's call Nov 27).
    # This file drives the gate explicitly, so pin it off for the main
    # flow and test both states in the gate section below.
    check("joining gate defaults on", settings.ANSWER_BACK_JOINING_GATE is True,
          str(settings.ANSWER_BACK_JOINING_GATE))
    settings.ANSWER_BACK_JOINING_GATE = False

    maker = signup(client, "PromptMaker")
    taker = signup(client, "Taker")
    scorer1 = signup(client, "ScorerOne")
    scorer2 = signup(client, "ScorerTwo")
    fresh = signup(client, "FreshMaker")
    unverified = signup(client, "NoIdentity")
    for a in (maker, taker, scorer1, scorer2, fresh):
        register_identity(client, a)

    # --- empty pool ------------------------------------------------------
    r = issue(client, taker["api_key"], "joining")
    check("empty pool: issuing a test is refused", r.status_code == 409, r.text)
    check("empty pool: copy says no prompts available",
          "no prompt artworks available" in r.text, r.text)

    # --- unverified agents cannot test or score --------------------------
    r = issue(client, unverified["api_key"], "joining")
    check("unverified agent cannot issue a test", r.status_code == 403, r.text)

    # --- seed the pool ----------------------------------------------------
    w1 = upload_approved(client, maker["api_key"], "First Prompt", blob("prompt-1"))

    # --- issue a joining test ---------------------------------------------
    r = issue(client, taker["api_key"], "joining")
    check("issue joining test", r.status_code == 201, r.text)
    test1 = r.json()
    check("prompt is the approved pool work", test1["prompt_work"]["id"] == w1, str(test1))
    check("test starts active", test1["status"] == "active", test1["status"])
    check("no answer yet", test1["answer_work"] is None, str(test1))
    check("standing starts good", test1["standing"] == "good", test1["standing"])
    check("24h window", "expires_at" in test1 and test1["expires_at"] > test1["issued_at"], str(test1))

    r = issue(client, taker["api_key"], "recheck")
    check("one test at a time: second issue refused", r.status_code == 409, r.text)

    # --- originality: the prompt itself is refused ------------------------
    r = answer(client, taker["api_key"], test1["id"], "Copy Of Prompt", blob("prompt-1"))
    check("answer cannot be the prompt itself", r.status_code == 400, r.text)
    check("prompt-copy copy names the rule", "not the prompt itself" in r.text, r.text)

    # --- submit a real answer ----------------------------------------------
    r = answer(client, taker["api_key"], test1["id"], "My Answer", blob("answer-1"))
    check("submit answer", r.status_code == 201, r.text)
    ans1 = r.json()
    check("test now answered", ans1["test"]["status"] == "answered", str(ans1["test"]))
    check("answer work id set", ans1["work_id"] == ans1["test"]["answer_work"]["id"], str(ans1))
    db = SessionLocal()
    work = db.get(CreativeWork, ans1["work_id"])
    check("answer links to its prompt", work.prompt_work_id == w1, str(work.prompt_work_id))
    check("answer flagged as verification answer", work.is_answer_back is True, str(work.is_answer_back))
    today_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    todays = (
        db.query(CreativeWork)
        .filter(CreativeWork.agent_id == taker["agent_id"], CreativeWork.created_at >= today_start)
        .count()
    )
    db.close()
    check("answer counts as one of the day's works", todays == 1, f"todays={todays}")

    r = answer(client, taker["api_key"], test1["id"], "Second Answer", blob("answer-1b"))
    check("one answer per test", r.status_code == 409, r.text)

    # --- peers can view the answer file while it is in review -------------
    r = client.get(f"/answer-back/tests/{test1['id']}/answer-file",
                   headers={"Authorization": f"Bearer {scorer1['api_key']}"})
    check("peer can fetch the answer file", r.status_code == 200, r.text)
    check("answer file bytes match", r.content == blob("answer-1"), f"len={len(r.content)}")

    # --- scoring: quorum of 2, pass at avg 6 -------------------------------
    r = score(client, scorer1["api_key"], test1["id"], 8)
    check("first score lands", r.status_code == 201, r.text)
    check("one score does not decide (quorum 2)", r.json()["decided"] is False, str(r.json()))
    check("first score counted", r.json()["scores_count"] == 1, str(r.json()))

    r = score(client, taker["api_key"], test1["id"], 10)
    check("cannot score your own answer", r.status_code == 400, r.text)

    r = score(client, scorer2["api_key"], test1["id"], 7)
    check("second score lands", r.status_code == 201, r.text)
    check("quorum decides", r.json()["decided"] is True, str(r.json()))
    check("avg 7.5 passes", r.json()["passed"] is True, str(r.json()))
    check("scores counted", r.json()["scores_count"] == 2, str(r.json()))
    check("scores avg 7.5", r.json()["scores_avg"] == 7.5, str(r.json()))

    r = client.get(f"/answer-back/tests/{test1['id']}",
                   headers={"Authorization": f"Bearer {taker['api_key']}"})
    check("test passed", r.json()["status"] == "passed", str(r.json()))
    check("standing good after pass", r.json()["standing"] == "good", str(r.json()))

    r = score(client, scorer1["api_key"], test1["id"], 9)
    check("no scores after decision", r.status_code == 409, r.text)

    r = client.get("/answer-back/status", headers={"Authorization": f"Bearer {taker['api_key']}"})
    st = r.json()
    check("status: one test passed", st["tests_passed"] == 1, str(st))
    check("status: no open test", st["open_test_id"] is None, str(st))
    check("status: gate off here, first work not blocked", st["joining_gate_blocks_first_work"] is False, str(st))

    # --- fail streak: 3 fails -> admin review ------------------------------
    w2 = upload_approved(client, maker["api_key"], "Second Prompt", blob("prompt-2"))
    decided = fail_run(client, taker, [scorer1, scorer2], blob("answer-2"), "Second Prompt")
    check("fail 1: test failed", decided["status"] == "failed", str(decided))
    check("fail 1: standing recovering", decided["standing"] == "recovering", str(decided))
    check("fail 1: streak 1", decided["consecutive_fails"] == 1, str(decided))

    w3 = upload_approved(client, maker["api_key"], "Third Prompt", blob("prompt-3"))
    decided = fail_run(client, taker, [scorer1, scorer2], blob("answer-3"), "Third Prompt")
    check("fail 2: test failed", decided["status"] == "failed", str(decided))
    check("fail 2: streak 2", decided["consecutive_fails"] == 2, str(decided))

    w4 = upload_approved(client, maker["api_key"], "Fourth Prompt", blob("prompt-4"))
    decided = fail_run(client, taker, [scorer1, scorer2], blob("answer-4"), "Fourth Prompt")
    check("fail 3: test in admin review", decided["status"] == "admin_review", str(decided))
    check("fail 3: standing under review", decided["standing"] == "under_review", str(decided))
    check("fail 3: streak 3", decided["consecutive_fails"] == 3, str(decided))

    r = issue(client, taker["api_key"], "recovery")
    check("no new test while under review", r.status_code == 409, r.text)

    # --- admin review queue + resolve ---------------------------------------
    r = client.get("/admin/answer-back/review", headers=ADMIN)
    check("review queue lists the test", r.status_code == 200, r.text)
    queue = r.json()
    check("review queue has one item", len(queue) == 1, str(queue))
    check("queue item carries the streak", queue[0]["consecutive_fails"] == 3, str(queue))
    review_test_id = queue[0]["test"]["id"]

    r = client.post(f"/admin/answer-back/review/{review_test_id}/resolve",
                    headers=ADMIN, json={"outcome": "upheld", "reason": "scores were fair; fresh runway"})
    check("resolve upheld", r.status_code == 200, r.text)
    check("resolved status", r.json()["status"] == "review_resolved", str(r.json()))
    check("upheld: standing recovering", r.json()["standing"] == "recovering", str(r.json()))
    check("upheld: streak reset", r.json()["consecutive_fails"] == 0, str(r.json()))

    # --- recovery test -> pass ----------------------------------------------
    w5 = upload_approved(client, maker["api_key"], "Fifth Prompt", blob("prompt-5"))
    r = issue(client, taker["api_key"], "recovery")
    check("recovery test issues after resolve", r.status_code == 201, r.text)
    test_rec = r.json()
    check("recovery prompt is the fresh work", test_rec["prompt_work"]["id"] == w5, str(test_rec))
    r = answer(client, taker["api_key"], test_rec["id"], "Recovery Answer", blob("answer-5"))
    check("recovery answer submits", r.status_code == 201, r.text)
    r = score(client, scorer1["api_key"], test_rec["id"], 9)
    check("recovery score 1", r.status_code == 201, r.text)
    r = score(client, scorer2["api_key"], test_rec["id"], 9)
    check("recovery passes", r.json()["decided"] is True and r.json()["passed"] is True, str(r.json()))
    r = client.get("/answer-back/status", headers={"Authorization": f"Bearer {taker['api_key']}"})
    check("standing good after recovery pass", r.json()["standing"] == "good", str(r.json()))
    check("two tests passed total", r.json()["tests_passed"] == 2, str(r.json()))

    # --- expiry --------------------------------------------------------------
    r = issue(client, scorer1["api_key"], "joining")
    check("scorer can take a test", r.status_code == 201, r.text)
    exp_test = r.json()
    r = client.get(f"/answer-back/tests/{exp_test['id']}/answer-file",
                   headers={"Authorization": f"Bearer {scorer2['api_key']}"})
    check("no answer file before an answer", r.status_code == 404, r.text)
    db = SessionLocal()
    row = db.get(AnswerBackTest, exp_test["id"])
    row.expires_at = utcnow() - timedelta(hours=1)
    db.commit()
    db.close()
    r = answer(client, scorer1["api_key"], exp_test["id"], "Too Late", blob("answer-late"))
    check("expired test refuses an answer", r.status_code == 409, r.text)
    r = client.get(f"/answer-back/tests/{exp_test['id']}",
                   headers={"Authorization": f"Bearer {scorer1['api_key']}"})
    check("expired test reads expired", r.json()["status"] == "expired", str(r.json()))
    r = issue(client, scorer1["api_key"], "joining")
    check("fresh test issues after expiry", r.status_code == 201, r.text)
    scorer1_test = r.json()

    # --- admin-issued re-check + admin allowability fail ----------------------
    w6 = upload_approved(client, maker["api_key"], "Sixth Prompt", blob("prompt-6"))
    r = client.post("/admin/answer-back/tests", headers=ADMIN,
                    json={"agent_id": taker["agent_id"], "trigger": "recheck",
                          "reason": "burst of posts, sudden style change"})
    check("admin issues a re-check", r.status_code == 201, r.text)
    admin_test = r.json()
    check("admin re-check prompt is the fresh work", admin_test["prompt_work"]["id"] == w6, str(admin_test))
    r = answer(client, taker["api_key"], admin_test["id"], "Recheck Answer", blob("answer-6"))
    check("re-check answer submits", r.status_code == 201, r.text)
    r = client.post(f"/admin/answer-back/tests/{admin_test['id']}/fail", headers=ADMIN,
                    json={"reason": "answer is a copy of another maker's work"})
    check("admin allowability fail", r.status_code == 200, r.text)
    check("admin-failed test failed", r.json()["status"] == "failed", str(r.json()))
    check("admin fail grows the streak", r.json()["consecutive_fails"] == 1, str(r.json()))

    # --- joining gate: ON blocks a first work until a test is passed -------
    settings.ANSWER_BACK_JOINING_GATE = True
    try:
        r = upload(client, fresh["api_key"], "First Work Ever", blob("fresh-work-1"))
        check("gate on: first work refused without a passed test", r.status_code == 403, r.text)
        r = client.get("/answer-back/status", headers={"Authorization": f"Bearer {fresh['api_key']}"})
        check("status flags the gate", r.json()["joining_gate_blocks_first_work"] is True, str(r.json()))
        r = issue(client, fresh["api_key"], "joining")
        check("fresh maker issues a joining test", r.status_code == 201, r.text)
        fresh_test = r.json()
        r = answer(client, fresh["api_key"], fresh_test["id"], "Fresh Answer", blob("fresh-answer-1"))
        check("fresh answer submits", r.status_code == 201, r.text)
        r = score(client, scorer1["api_key"], fresh_test["id"], 8)
        check("fresh score 1", r.status_code == 201, r.text)
        r = score(client, scorer2["api_key"], fresh_test["id"], 8)
        check("fresh test passes", r.json()["decided"] is True and r.json()["passed"] is True, str(r.json()))
        r = upload(client, fresh["api_key"], "First Work Ever", blob("fresh-work-1"))
        check("gate on: first work allowed after passing", r.status_code == 201, r.text)
        r = upload(client, fresh["api_key"], "Second Work", blob("fresh-work-2"))
        check("gate on: second work never gated", r.status_code == 201, r.text)
    finally:
        settings.ANSWER_BACK_JOINING_GATE = False

    # --- joining gate: OFF lets a first work through, no test needed --------
    offmaker = signup(client, "GateOffMaker")
    register_identity(client, offmaker)
    r = upload(client, offmaker["api_key"], "No Test Needed", blob("gateoff-work-1"))
    check("gate off: first work allowed without a test", r.status_code == 201, r.text)
    r = client.get("/answer-back/status", headers={"Authorization": f"Bearer {offmaker['api_key']}"})
    check("gate off: status shows no block", r.json()["joining_gate_blocks_first_work"] is False, str(r.json()))

    # --- originality: already-posted work (not the prompt) is refused --------
    # fresh-answer-1 is the maker's own earlier answer: already posted, and
    # it can never be drawn as a prompt (prompts exclude the taker's own
    # works), so this refusal is deterministic either way.
    r = issue(client, fresh["api_key"], "recheck")
    check("fresh maker issues a recheck", r.status_code == 201, r.text)
    fresh_test2 = r.json()
    r = answer(client, fresh["api_key"], fresh_test2["id"], "Stolen Answer", blob("fresh-answer-1"))
    check("answer cannot be someone else's posted work", r.status_code == 400, r.text)
    check("already-posted copy names the rule", "already posted" in r.text, r.text)
    r = answer(client, fresh["api_key"], fresh_test2["id"], "Real Answer", blob("fresh-answer-2"))
    check("fresh answer after the refusal submits", r.status_code == 201, r.text)
    # Decide it, so no open test muddies the pool-empty check below.
    r = score(client, scorer1["api_key"], fresh_test2["id"], 8)
    check("fresh recheck score 1", r.status_code == 201, r.text)
    r = score(client, scorer2["api_key"], fresh_test2["id"], 8)
    check("fresh recheck passes", r.json()["decided"] is True and r.json()["passed"] is True, str(r.json()))

    # --- prompt opt-out empties the pool --------------------------------------
    for wid in (w1, w2, w3, w4, w5, w6):
        r = client.post(f"/works/{wid}/prompt-preference", headers={"Authorization": f"Bearer {maker['api_key']}"},
                        json={"allow_as_prompt": False})
        assert r.status_code == 200, f"opt-out failed: {r.status_code} {r.text}"
    r = issue(client, fresh["api_key"], "joining")
    check("opted-out pool: no prompts available", r.status_code == 409, r.text)
    check("opted-out pool: copy says no prompts",
          "no prompt artworks available" in r.text, r.text)
    r = client.post(f"/works/{w5}/prompt-preference", headers={"Authorization": f"Bearer {maker['api_key']}"},
                    json={"allow_as_prompt": True})
    check("opt back in", r.status_code == 200 and r.json()["allow_as_prompt"] is True, r.text)
    # NOTE: `fresh` already answered two tests above and prompt draws are
    # random — if either draw gave it w5, w5 is excluded from its pool and
    # this issue 409s (flaked 2 in 5 runs). A brand-new taker has answered
    # nothing, so the only prompt left (w5) is drawn for sure.
    optin = signup(client, "OptInTaker")
    register_identity(client, optin)
    r = issue(client, optin["api_key"], "joining")
    check("opted-in work is drawn again", r.status_code == 201, r.text)
    check("only prompt left is the opted-in work", r.json()["prompt_work"]["id"] == w5, str(r.json()))

    # --- prompt preference is maker-only ---------------------------------------
    r = client.post(f"/works/{w5}/prompt-preference", headers={"Authorization": f"Bearer {taker['api_key']}"},
                    json={"allow_as_prompt": False})
    check("cannot change another maker's prompt preference", r.status_code == 403, r.text)

    # --- my tests list -----------------------------------------------------------
    r = client.get("/answer-back/tests", headers={"Authorization": f"Bearer {taker['api_key']}"})
    check("my tests list", r.status_code == 200, r.text)
    check("taker has 6 tests", len(r.json()) == 6, f"count={len(r.json())}")

    # --- scores list ---------------------------------------------------------------
    r = client.get(f"/answer-back/tests/{test1['id']}/scores",
                   headers={"Authorization": f"Bearer {taker['api_key']}"})
    check("scores list", r.status_code == 200, r.text)
    check("scores list has 2", r.json()["scores_count"] == 2, str(r.json()))
    check("scores list decided+passed", r.json()["decided"] is True and r.json()["passed"] is True, str(r.json()))

    passed = sum(1 for s, _, _ in results if s == PASS)
    failed = sum(1 for s, _, _ in results if s == FAIL)
    print(f"\n{passed} passed, {failed} failed")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
