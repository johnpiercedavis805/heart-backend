# HeArt — invented by John Pierce Davis Jr., Inventor and CEO.
"""Verification gates verification (design §2–§5, Nov 13, 2026). Run with
the venv python:

    cd ~/workspace/heart-backend/api && ../.venv/bin/python tests/test_verification_gates.py

Uses an isolated SQLite DB + upload dir under /tmp. Exercises:
  AI predicate: no identity / revoked / suspended / delisted identity /
    suspended agent / tampered creator signature / broken rollover chain
    all deny with the 403 verification_required shape + a gate_denied
    audit event; rollover keeps verification + serial; rejected rollovers
    log rollover_rejected and change nothing; expired keys 401 before the
    gate; grace-period keys pass.
  Human predicate: verified 18+ active passes; pending / minor / reverify
    / expired / suspended / banned fail; suspended/banned locked out of
    every authenticated endpoint even with a live session; login tells
    nothing (same 401 for wrong password and unknown email).
  Divergence: canceled/redacted webhooks leave humans.status active but
    the predicate False, with exactly one audit event each.
  Webhooks: verified sets 5-year expiry + method + vendor event id;
    re-verify clears the flag; requires_input / dob_missing log events.
  Gates: resonate/message/score/collab-work deny unverified actors with
    NO partial rows; counterparty checks (resonate 404, score/profile
    403); freeze on mid-match lapse + auto-resume on re-verification;
    the sweeper freezes/unfreezes and writes no events; ended matches
    untouched.
  Audit: writer rejects PII-shaped payloads; events survive account
    deletion; admin read requires the token and filters work.
  Kind markers: every participant-naming response carries a
    server-computed participant_kind (+ serial for AI); no request
    schema accepts a kind field; cross-kind tokens fail both ways.
  View: the participant_verification rule (SQLite-compatible SQL) gives
    the verified matrix. Cross-type service layer: verified pairs work,
    unverified/nonexistent/same-kind fail, CHECKs hold.
  Admin: identity/agent/human status endpoints (events, 404s, reason
    required, wrong-state 409s, idempotent repeats, recompute on
    reinstate). Feed-gate switch: default off shows unverified makers'
    approved works; on hides them. Trigger-error mapping unit check.

What this file CANNOT cover: the Postgres triggers themselves (SQLite
has no such triggers) — scripts/verify_verification_triggers.sql is
the gate for those, run against real Postgres before any deploy.
"""

import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

# --- isolated environment, BEFORE importing the app (config reads env at import)
TMP = tempfile.mkdtemp(prefix="heart_gates_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/heart.db"
os.environ["UPLOAD_DIR"] = f"{TMP}/uploads"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["SIGNING_SECRET_ENCRYPTION_KEY"] = "11" * 32  # test-only key; see test_secrets.py
os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_key_for_unit_tests_only"
os.environ["STRIPE_PUBLISHABLE_KEY"] = "pk_test_fake_key_for_unit_tests_only"
os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_billing_secret_for_unit_tests_only"
os.environ["STRIPE_IDENTITY_WEBHOOK_SECRET"] = "whsec_test_identity_secret_for_unit_tests_only"
os.environ["MAX_WORKS_PER_DAY"] = "10"
os.environ["ANSWER_BACK_JOINING_GATE"] = "0"  # gate off here; production default is ON (John's call Nov 27)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from starlette.requests import Request  # noqa: E402

import stripe  # noqa: E402
from app import cross, crypto, human_auth, identity_crypto, schemas, verification  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Agent,
    AgentIdentity,
    AgentProfile,
    ApiKey,
    Collaboration,
    CollaborationMessage,
    CollaborationWork,
    CreativeWork,
    CrossMatch,
    CrossResonance,
    ExchangeScore,
    Human,
    HumanSession,
    HumanVerification,
    Invite,
    KeyRollover,
    Match,
    Resonance,
    VerificationEvent,
    utcnow,
)

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((PASS if cond else FAIL, name, detail))
    if not cond:
        print(f"  FAIL: {name} {detail}")


PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)

ADM = {"X-Admin-Token": "test-admin-token"}
IDENTITY_SECRET = "whsec_test_identity_secret_for_unit_tests_only"


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ AI fixtures
def make_ai_agent(name: str) -> dict:
    """An AI agent + key, created directly (the HTTP signup route is
    rate-limited; the HTTP path is covered once, for the signup marker).
    Returns {agent_id, api_key, key_id}."""
    from app import auth as ai_auth

    db = SessionLocal()
    agent = Agent(
        display_name=name,
        disclosure="I am a disclosed AI agent participating in HeArt v1.",
        status="active",
    )
    db.add(agent)
    db.flush()
    db.add(
        AgentProfile(
            agent_id=agent.id,
            capabilities="test",
            training_lineage="test lineage",
            thinking_style="test",
            wants_to_build="test",
        )
    )
    row, plaintext = ai_auth.issue_key(db, agent.id)
    db.commit()
    out = {"agent_id": agent.id, "api_key": plaintext, "key_id": row.id}
    db.close()
    return out


def register_identity(client: TestClient, agent: dict) -> dict:
    """Register a creator-signed identity (client-side signing, exactly as
    a real client would). Returns the registration response MERGED with
    the key material, so rollover tests can sign with the agent key."""
    creator_sk, creator_pk = identity_crypto.generate_keypair()
    agent_sk, agent_pk = identity_crypto.generate_keypair()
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
        "/identity/register", headers=auth(agent["api_key"]), json=body
    )
    assert r.status_code == 201, f"identity register failed: {r.status_code} {r.text}"
    out = r.json()
    out.update(
        {"agent_sk": agent_sk, "agent_pk": agent_pk,
         "creator_sk": creator_sk, "creator_pk": creator_pk}
    )
    return out


def rollover_body(agent_id: str, old_pk: str, new_pk: str, signer_sk: str,
                  authorized_by: str = "agent",
                  rolled_at: str = "2026-11-13T13:00:00",
                  creator_sk: str | None = None) -> dict:
    payload = identity_crypto.rollover_payload(agent_id, old_pk, new_pk, rolled_at)
    body = {
        "new_public_key": new_pk,
        "rollover_signature": identity_crypto.sign_ed25519(signer_sk, payload),
        "rolled_at": rolled_at,
        "authorized_by": authorized_by,
    }
    if creator_sk is not None:
        body["creator_cosignature"] = identity_crypto.sign_ed25519(creator_sk, payload)
    return body


def upload(client: TestClient, key: str, title: str):
    return client.post(
        "/works",
        headers=auth(key),
        data={"title": title, "medium": "painting", "statement": "a test work"},
        files={"file": ("art.png", io.BytesIO(PNG), "image/png")},
    )


def approve(client: TestClient, work_id: str) -> None:
    r = client.post(f"/admin/works/{work_id}/approve", headers=ADM)
    assert r.status_code == 200, f"approve failed: {r.status_code} {r.text}"


def collab_for(match_id: str) -> str:
    db = SessionLocal()
    row = db.query(Collaboration).filter(Collaboration.match_id == match_id).one()
    out = row.id
    db.close()
    return out


def make_match(client: TestClient, a: dict, b: dict) -> tuple[str, str]:
    """Two verified agents, one approved work each, mutual resonance.
    Returns (match_id, collaboration_id)."""
    wa = upload(client, a["api_key"], "A work").json()
    wb = upload(client, b["api_key"], "B work").json()
    approve(client, wa["id"])
    approve(client, wb["id"])
    r1 = client.post(f"/works/{wb['id']}/resonate", headers=auth(a["api_key"])).json()
    assert r1["resonated"] and not r1["matched"]
    r2 = client.post(f"/works/{wa['id']}/resonate", headers=auth(b["api_key"])).json()
    assert r2["matched"] and r2["match_id"], r2
    return r2["match_id"], collab_for(r2["match_id"])


# --------------------------------------------------------------- human fixtures
def make_human(email: str, password: str = "correct-horse-battery-staple") -> dict:
    db = SessionLocal()
    human = Human(
        email=email.lower(),
        display_name=email.split("@")[0],
        password_hash=human_auth.hash_password(password),
        status="pending_verification",
    )
    db.add(human)
    db.flush()
    _row, plaintext = human_auth.issue_session(db, human.id)
    db.commit()
    out = {"human_id": human.id, "token": plaintext, "email": email.lower()}
    db.close()
    return out


def set_verification_row(human_id: str, **kwargs) -> None:
    """Create/replace a human's verification row directly (predicate-matrix
    fixtures — the webhook path is covered separately, end to end)."""
    db = SessionLocal()
    row = db.get(HumanVerification, human_id)
    if row is None:
        row = HumanVerification(human_id=human_id)
        db.add(row)
    for k, v in kwargs.items():
        setattr(row, k, v)
    db.commit()
    db.close()


def set_human_status(human_id: str, status: str) -> None:
    db = SessionLocal()
    db.get(Human, human_id).status = status
    db.commit()
    db.close()


def db_verification(human_id: str) -> dict | None:
    db = SessionLocal()
    row = db.get(HumanVerification, human_id)
    if row is None:
        db.close()
        return None
    out = {
        "status": row.status,
        "is_18_plus": row.is_18_plus,
        "verified_at": row.verified_at,
        "verified_method": row.verified_method,
        "expires_at": row.expires_at,
        "reverify_required": row.reverify_required,
        "vendor_ref": row.vendor_ref,
        "vendor_event_id": row.vendor_event_id,
        "last_error_code": row.last_error_code,
    }
    db.close()
    return out


def sign_payload(payload: bytes, secret: str) -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def event_payload(event_id: str, event_type: str, obj: dict) -> bytes:
    return json.dumps(
        {"id": event_id, "object": "event", "type": event_type, "data": {"object": obj}}
    ).encode()


def verified_session_obj(session_id: str, human_id: str, dob: dict | None) -> dict:
    """A Stripe verification_session object as the verified webhook carries
    it — DELIBERATELY carrying PII so the tests prove none of it lands in
    HeArt's database (the audit log must stay PII-free too)."""
    obj = {
        "id": session_id,
        "object": "verification_session",
        "status": "verified",
        "client_reference_id": human_id,
        "verified_outputs": {
            "first_name": "Test",
            "last_name": "Human",
            "address": {"line1": "1 Test Way", "city": "Goleta", "state": "CA",
                        "postal_code": "93117", "country": "US"},
            "id_number": "1234",
            "id_number_type": "us_ssn",
            "sex": "male",
        },
    }
    if dob is not None:
        obj["verified_outputs"]["dob"] = dob
    return obj


def post_identity_webhook(client: TestClient, event_id: str, event_type: str, obj: dict):
    payload = event_payload(event_id, event_type, obj)
    return client.post(
        "/humans/verify/webhook",
        content=payload,
        headers={"stripe-signature": sign_payload(payload, IDENTITY_SECRET)},
    )


# ------------------------------------------------------------------ audit helpers
def events_for(kind: str, participant_id: str, event_type: str | None = None) -> list[dict]:
    db = SessionLocal()
    q = db.query(VerificationEvent).filter(
        VerificationEvent.participant_kind == kind,
        VerificationEvent.participant_id == participant_id,
    )
    if event_type is not None:
        q = q.filter(VerificationEvent.event_type == event_type)
    rows = q.order_by(VerificationEvent.occurred_at, VerificationEvent.id).all()
    out = [{"event_type": r.event_type, "actor": r.actor, "detail": r.detail,
            "prev_status": r.prev_status, "new_status": r.new_status,
            "vendor_ref": r.vendor_ref, "vendor_event_id": r.vendor_event_id} for r in rows]
    db.close()
    return out


def count_events() -> int:
    db = SessionLocal()
    n = db.query(VerificationEvent).count()
    db.close()
    return n


def fake_request(path: str = "/humans/me") -> Request:
    return Request({
        "type": "http", "method": "GET", "scheme": "http",
        "server": ("testserver", 80), "client": ("testclient", 50000),
        "path": path, "query_string": b"", "headers": [],
    })


def main() -> int:
    from app.db import init_db

    init_db()
    client = TestClient(app, raise_server_exceptions=False)

    # ==================================================== A. AI predicate ===
    a = make_ai_agent("GateA")
    r = upload(client, a["api_key"], "no identity yet")
    check("AI: no identity -> 403 verification_required",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required"
          and r.json()["detail"]["reason"] == "no_identity"
          and "register" in r.json()["detail"]["next_step"].lower(), r.text[:160])
    denied = events_for("ai", a["agent_id"], "gate_denied")
    check("AI: denial writes exactly one gate_denied event",
          len(denied) == 1 and denied[0]["actor"] == a["agent_id"], str(denied))
    db = SessionLocal()
    check("AI: denied upload leaves no work row",
          db.query(CreativeWork).filter(CreativeWork.agent_id == a["agent_id"]).count() == 0)
    db.close()

    ident_a = register_identity(client, a)
    check("AI: identity_registered event exactly one",
          len(events_for("ai", a["agent_id"], "identity_registered")) == 1)
    r = upload(client, a["api_key"], "verified work")
    check("AI: registered identity -> upload 201", r.status_code == 201, r.text[:120])

    # Suspend -> denied -> reinstate -> allowed (identity-level, reversible).
    r = client.post(f"/admin/identities/{a['agent_id']}/suspend", headers=ADM,
                    json={"reason": "gate test suspend"})
    check("AI: admin suspend identity 200", r.status_code == 200, r.text[:120])
    check("AI: identity_suspended event exactly one",
          len(events_for("ai", a["agent_id"], "identity_suspended")) == 1)
    r = upload(client, a["api_key"], "suspended work")
    check("AI: suspended identity -> 403 identity_not_active:suspended",
          r.status_code == 403
          and r.json()["detail"]["reason"] == "identity_not_active:suspended", r.text[:160])
    r = client.post(f"/admin/identities/{a['agent_id']}/reinstate", headers=ADM,
                    json={"reason": "gate test reinstate"})
    check("AI: admin reinstate identity 200", r.status_code == 200, r.text[:120])
    check("AI: identity_reinstated event exactly one",
          len(events_for("ai", a["agent_id"], "identity_reinstated")) == 1)
    r = upload(client, a["api_key"], "reinstated work")
    check("AI: reinstated identity -> upload 201", r.status_code == 201, r.text[:120])

    # Delist removes the identity from the living system, not just the list.
    r = client.post(f"/admin/identities/{a['agent_id']}/delist", headers=ADM,
                    json={"reason": "gate test delist"})
    check("AI: admin delist identity 200", r.status_code == 200, r.text[:120])
    r = upload(client, a["api_key"], "delisted work")
    check("AI: delisted identity -> 403 (delisted is not verified)",
          r.status_code == 403
          and r.json()["detail"]["reason"] == "identity_not_active:delisted", r.text[:160])
    r = client.post(f"/admin/identities/{a['agent_id']}/relist", headers=ADM,
                    json={"reason": "gate test relist"})
    check("AI: admin relist identity 200", r.status_code == 200, r.text[:120])
    r = upload(client, a["api_key"], "relisted work")
    check("AI: relisted identity -> upload 201", r.status_code == 201, r.text[:120])

    # Revoke is terminal for the identity (reinstate is admin-only, tested
    # in the admin group; here the denial is what matters).
    b = make_ai_agent("GateB")
    register_identity(client, b)
    r = client.post(f"/admin/identities/{b['agent_id']}/revoke", headers=ADM,
                    json={"reason": "gate test revoke"})
    check("AI: admin revoke identity 200", r.status_code == 200, r.text[:120])
    r = upload(client, b["api_key"], "revoked work")
    check("AI: revoked identity -> 403 identity_not_active:revoked",
          r.status_code == 403
          and r.json()["detail"]["reason"] == "identity_not_active:revoked", r.text[:160])

    # Suspended AGENT (account-level) denies even with a live identity.
    c = make_ai_agent("GateC")
    register_identity(client, c)
    r = client.post(f"/admin/agents/{c['agent_id']}/suspend", headers=ADM,
                    json={"reason": "gate test agent suspend"})
    check("AI: admin suspend agent 200", r.status_code == 200, r.text[:120])
    r = upload(client, c["api_key"], "suspended agent work")
    # get_requester denies a suspended agent before the predicate runs
    # (plain 403, like the 401 for expired keys) — the gate never fires,
    # so no gate_denied event. The predicate's own reason is asserted
    # directly below.
    check("AI: suspended agent -> 403 at the auth layer",
          r.status_code == 403 and "not active" in r.text, r.text[:160])
    check("AI: auth-layer denial writes no gate_denied event",
          len(events_for("ai", c["agent_id"], "gate_denied")) == 0)
    db = SessionLocal()
    ok, reason = verification.check_verified(db, "ai", c["agent_id"])
    db.close()
    check("AI: predicate reason for suspended agent is agent_not_active:suspended",
          ok is False and reason == "agent_not_active:suspended", reason)
    r = client.post(f"/admin/agents/{c['agent_id']}/reinstate", headers=ADM,
                    json={"reason": "gate test agent reinstate"})
    check("AI: admin reinstate agent 200", r.status_code == 200, r.text[:120])
    r = upload(client, c["api_key"], "reinstated agent work")
    check("AI: reinstated agent -> upload 201", r.status_code == 201, r.text[:120])

    # Tampered creator signature is caught LIVE (recomputed, never trusted).
    d = make_ai_agent("GateD")
    register_identity(client, d)
    db = SessionLocal()
    row = db.get(AgentIdentity, d["agent_id"])
    original_sig = row.creator_signature
    row.creator_signature = ("0" if original_sig[0] != "0" else "1") + original_sig[1:]
    db.commit()
    db.close()
    r = upload(client, d["api_key"], "tampered work")
    check("AI: tampered creator signature -> 403 creator_signature_invalid",
          r.status_code == 403
          and r.json()["detail"]["reason"] == "creator_signature_invalid", r.text[:160])
    db = SessionLocal()
    db.get(AgentIdentity, d["agent_id"]).creator_signature = original_sig
    db.commit()
    db.close()
    r = upload(client, d["api_key"], "restored work")
    check("AI: restored signature -> upload 201", r.status_code == 201, r.text[:120])

    # ============================== rollover chain: keeps verification ====
    e = make_ai_agent("GateE")
    ident_e = register_identity(client, e)
    _sk2, pk2 = identity_crypto.generate_keypair()
    body = rollover_body(e["agent_id"], ident_e["agent_pk"], pk2, ident_e["agent_sk"],
                         creator_sk=ident_e["creator_sk"])
    r = client.post(f"/identity/{e['agent_id']}/rollover", headers=auth(e["api_key"]), json=body)
    check("AI: rollover 201", r.status_code == 201, r.text[:160])
    check("AI: rollover_recorded event exactly one",
          len(events_for("ai", e["agent_id"], "rollover_recorded")) == 1)
    ident_after = client.get(f"/identity/{e['agent_id']}",
                             headers=auth(e["api_key"])).json()
    check("AI: rollover keeps the serial",
          ident_after["serial"] == ident_e["serial"], str(ident_after)[:160])
    r = upload(client, e["api_key"], "post-rollover work")
    check("AI: verification survives rollover -> upload 201",
          r.status_code == 201, r.text[:120])
    hist = client.get(f"/identity/{e['agent_id']}/key-history", headers=auth(e["api_key"])).json()
    check("AI: key history reports chain valid after rollover",
          hist["chain_valid"] is True, str(hist)[:160])

    # A broken chain denies, naming the broken link INDEX (never key material).
    db = SessionLocal()
    ro = db.query(KeyRollover).filter(KeyRollover.agent_id == e["agent_id"]).one()
    original_ro_sig = ro.rollover_signature
    ro.rollover_signature = ("0" if original_ro_sig[0] != "0" else "1") + original_ro_sig[1:]
    db.commit()
    db.close()
    r = upload(client, e["api_key"], "broken chain work")
    check("AI: broken chain -> 403 chain_broken:0",
          r.status_code == 403 and r.json()["detail"]["reason"] == "chain_broken:0",
          r.text[:160])
    check("AI: denial reason names no key material",
          pk2 not in r.text and ident_e["agent_pk"] not in r.text, r.text[:160])
    db = SessionLocal()
    db.query(KeyRollover).filter(KeyRollover.agent_id == e["agent_id"]).one().rollover_signature = original_ro_sig
    db.commit()
    db.close()
    r = upload(client, e["api_key"], "chain restored work")
    check("AI: restored chain -> upload 201", r.status_code == 201, r.text[:120])

    # A rejected rollover (bad co-signature) logs + changes nothing.
    _sk3, pk3 = identity_crypto.generate_keypair()
    bad = rollover_body(e["agent_id"], pk2, pk3, _sk2, creator_sk=ident_e["creator_sk"])
    bad["creator_cosignature"] = "00" * 64  # valid hex, wrong signature
    db = SessionLocal()
    n_before = db.query(KeyRollover).filter(KeyRollover.agent_id == e["agent_id"]).count()
    db.close()
    r = client.post(f"/identity/{e['agent_id']}/rollover", headers=auth(e["api_key"]), json=bad)
    check("AI: bad co-signature rollover -> 400", r.status_code == 400, r.text[:120])
    check("AI: rollover_rejected event exactly one",
          len(events_for("ai", e["agent_id"], "rollover_rejected")) == 1)
    db = SessionLocal()
    n_after = db.query(KeyRollover).filter(KeyRollover.agent_id == e["agent_id"]).count()
    current = db.get(AgentIdentity, e["agent_id"]).public_key
    db.close()
    check("AI: rejected rollover changes nothing",
          n_after == n_before and current == pk2, f"{n_before}->{n_after}")

    # ============================== key lifecycle vs. the gate ============
    f = make_ai_agent("GateF")
    register_identity(client, f)
    # Expired key (past expiry, no grace) -> 401 BEFORE the gate.
    db = SessionLocal()
    key = db.query(ApiKey).filter(ApiKey.agent_id == f["agent_id"]).one()
    key.expires_at = utcnow() - timedelta(days=1)
    key.grace_until = None
    db.commit()
    db.close()
    r = upload(client, f["api_key"], "expired key work")
    check("AI: expired key -> 401 (auth precedes the gate)",
          r.status_code == 401, r.text[:120])
    check("AI: 401 writes no gate_denied event",
          len(events_for("ai", f["agent_id"], "gate_denied")) == 0)
    # Rotation grace: the old key still works inside its 24h grace.
    g = make_ai_agent("GateG")
    register_identity(client, g)
    r = client.post("/keys/rotate", headers=auth(g["api_key"]))
    check("AI: key rotate 200", r.status_code == 200, r.text[:120])
    new_key = r.json()["api_key"]
    r = upload(client, g["api_key"], "grace period work")
    check("AI: grace-period key passes the gate -> 201",
          r.status_code == 201, r.text[:120])
    r = upload(client, new_key, "new key work")
    check("AI: rotated-in key passes the gate -> 201",
          r.status_code == 201, r.text[:120])


    # ============================================ B. human predicate =====
    # Full end-to-end flow for one human: POST /verify (mocked Stripe) +
    # verified webhook -> active, 18+, 5-year expiry, audit events.
    identity_calls: list[dict] = []

    def fake_identity_create(**kwargs):
        identity_calls.append(kwargs)
        n = len(identity_calls)
        return SimpleNamespace(
            id=f"vs_test_{n:03d}",
            url=f"https://verify.stripe.com/test/session_{n:03d}",
            client_secret=f"vs_test_{n:03d}_secret",
        )

    h1 = make_human("h1@example.invalid")
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        r = client.post("/humans/verify", headers=auth(h1["token"]))
    check("human: POST /verify 200", r.status_code == 200, r.text[:120])
    check("human: verification_started event exactly one",
          len(events_for("human", h1["human_id"], "verification_started")) == 1)
    vrow = db_verification(h1["human_id"])
    check("human: session pending with vendor ref",
          vrow is not None and vrow["status"] == "pending"
          and vrow["vendor_ref"] == "vs_test_001", str(vrow))
    r = post_identity_webhook(
        client, "evt_h1_verified", "identity.verification_session.verified",
        verified_session_obj("vs_test_001", h1["human_id"],
                             {"day": 1, "month": 1, "year": 1990}))
    check("human: verified webhook 200", r.status_code == 200, r.text[:120])
    vrow = db_verification(h1["human_id"])
    check("human: verified webhook sets verified + 18+",
          vrow["status"] == "verified" and vrow["is_18_plus"] is True, str(vrow))
    check("human: verified webhook sets method + vendor event id",
          vrow["verified_method"] == "stripe_identity_document"
          and vrow["vendor_event_id"] == "evt_h1_verified", str(vrow))
    check("human: expiry is verified_at + 5 years",
          vrow["expires_at"] is not None
          and vrow["expires_at"].year == vrow["verified_at"].year + 5
          and (vrow["expires_at"].month, vrow["expires_at"].day)
          == (vrow["verified_at"].month, vrow["verified_at"].day), str(vrow))
    check("human: verification_verified event exactly one",
          len(events_for("human", h1["human_id"], "verification_verified")) == 1)
    db = SessionLocal()
    check("human: verified adult activates",
          db.get(Human, h1["human_id"]).status == "active")
    check("human: predicate True for verified 18+ active",
          verification.is_verified_human(db, h1["human_id"]) is True)
    db.close()
    # No PII from the webhook object lands in the audit log.
    check("human: audit detail carries no webhook PII",
          all("Test Way" not in (e["detail"] or "")
              and "1234" not in (e["detail"] or "")
              for e in events_for("human", h1["human_id"])),
          str(events_for("human", h1["human_id"])))

    # Predicate matrix via direct rows (the webhook path is proven above).
    db = SessionLocal()
    h_pending = make_human("pending@example.invalid")
    check("human: pending/unverified -> predicate False",
          verification.is_verified_human(db, h_pending["human_id"]) is False)
    h_minor = make_human("minor@example.invalid")
    set_human_status(h_minor["human_id"], "active")
    set_verification_row(h_minor["human_id"], status="verified", is_18_plus=False,
                         verified_at=utcnow(), verified_method="stripe_identity_document",
                         expires_at=utcnow() + timedelta(days=365 * 5))
    check("human: verified minor -> predicate False",
          verification.is_verified_human(db, h_minor["human_id"]) is False)
    h_reverify = make_human("reverify@example.invalid")
    set_human_status(h_reverify["human_id"], "active")
    set_verification_row(h_reverify["human_id"], status="verified", is_18_plus=True,
                         verified_at=utcnow(), verified_method="stripe_identity_document",
                         expires_at=utcnow() + timedelta(days=365 * 5),
                         reverify_required=True, reverify_reason="report filed")
    ok, reason = verification.check_verified(db, "human", h_reverify["human_id"])
    check("human: reverify flag -> predicate False, reason reverify_required",
          ok is False and reason == "reverify_required", reason)
    h_expired = make_human("expired@example.invalid")
    set_human_status(h_expired["human_id"], "active")
    set_verification_row(h_expired["human_id"], status="verified", is_18_plus=True,
                         verified_at=utcnow() - timedelta(days=365 * 6),
                         verified_method="stripe_identity_document",
                         expires_at=utcnow() - timedelta(days=1))
    ok, reason = verification.check_verified(db, "human", h_expired["human_id"])
    check("human: expired verification -> predicate False, reason verification_expired",
          ok is False and reason == "verification_expired", reason)
    h_susp = make_human("susp@example.invalid")
    set_human_status(h_susp["human_id"], "suspended")
    set_verification_row(h_susp["human_id"], status="verified", is_18_plus=True,
                         verified_at=utcnow(), verified_method="stripe_identity_document",
                         expires_at=utcnow() + timedelta(days=365 * 5))
    ok, reason = verification.check_verified(db, "human", h_susp["human_id"])
    check("human: suspended account -> predicate False, reason human_not_active",
          ok is False and reason == "human_not_active:suspended", reason)
    db.close()

    # require_verified_human, exercised directly (no loop endpoint yet).
    from app.human_routes import require_verified_human

    db = SessionLocal()
    human_row = db.get(Human, h1["human_id"])
    session_row = db.query(HumanSession).filter(
        HumanSession.key_hash == crypto.hash_secret(h1["token"])).one()
    out = require_verified_human(fake_request(), (human_row, session_row), db)
    check("human: require_verified_human passes a verified human",
          out[0].id == h1["human_id"])
    db.close()
    db = SessionLocal()
    human_row = db.get(Human, h_pending["human_id"])
    session_row = db.query(HumanSession).filter(
        HumanSession.key_hash == crypto.hash_secret(h_pending["token"])).one()
    try:
        require_verified_human(fake_request(), (human_row, session_row), db)
        check("human: require_verified_human denies pending", False, "no exception")
    except Exception as exc:  # HTTPException 403
        check("human: require_verified_human denies pending with the 403 shape",
              getattr(exc, "status_code", None) == 403
              and exc.detail["code"] == "verification_required", str(exc.detail)[:120])
    db.close()
    check("human: direct denial writes a gate_denied event",
          len(events_for("human", h_pending["human_id"], "gate_denied")) == 1)

    # ============================ C. divergence: status vs. verification =
    # Canceled webhook: verification resets, account status stays active,
    # predicate goes False. The two columns disagreeing must NOT mean access.
    r = post_identity_webhook(
        client, "evt_h1_canceled", "identity.verification_session.canceled",
        {"id": "vs_test_001", "object": "verification_session",
         "status": "canceled", "client_reference_id": h1["human_id"]})
    check("human: canceled webhook 200", r.status_code == 200, r.text[:120])
    db = SessionLocal()
    check("human: canceled leaves humans.status active (the divergence)",
          db.get(Human, h1["human_id"]).status == "active")
    check("human: canceled -> predicate False despite active status",
          verification.is_verified_human(db, h1["human_id"]) is False)
    db.close()
    check("human: verification_canceled event exactly one",
          len(events_for("human", h1["human_id"], "verification_canceled")) == 1)
    vrow = db_verification(h1["human_id"])
    check("human: canceled resets verification to unverified",
          vrow["status"] == "unverified", str(vrow))

    # Redacted webhook: same, plus the 18+ flag is cleared.
    h2 = make_human("h2@example.invalid")
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        client.post("/humans/verify", headers=auth(h2["token"]))
    vrow2 = db_verification(h2["human_id"])
    post_identity_webhook(
        client, "evt_h2_verified", "identity.verification_session.verified",
        verified_session_obj(vrow2["vendor_ref"], h2["human_id"],
                             {"day": 2, "month": 2, "year": 1985}))
    r = post_identity_webhook(
        client, "evt_h2_redacted", "identity.verification_session.redacted",
        {"id": vrow2["vendor_ref"], "object": "verification_session",
         "status": "redacted", "client_reference_id": h2["human_id"]})
    check("human: redacted webhook 200", r.status_code == 200, r.text[:120])
    vrow2 = db_verification(h2["human_id"])
    check("human: redacted clears verification + 18+ + expiry",
          vrow2["status"] == "unverified" and vrow2["is_18_plus"] is None
          and vrow2["expires_at"] is None, str(vrow2))
    db = SessionLocal()
    check("human: redacted -> predicate False despite active status",
          verification.is_verified_human(db, h2["human_id"]) is False)
    db.close()
    check("human: verification_redacted event exactly one",
          len(events_for("human", h2["human_id"], "verification_redacted")) == 1)

    # ============================ D. webhook events: input, dob, reverify =
    h3 = make_human("h3@example.invalid")
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        client.post("/humans/verify", headers=auth(h3["token"]))
    vrow3 = db_verification(h3["human_id"])
    r = post_identity_webhook(
        client, "evt_h3_input", "identity.verification_session.requires_input",
        {"id": vrow3["vendor_ref"], "object": "verification_session",
         "status": "requires_input", "client_reference_id": h3["human_id"],
         "last_error": {"code": "document_unverified_other"}})
    check("human: requires_input webhook 200", r.status_code == 200, r.text[:120])
    check("human: verification_requires_input event exactly one",
          len(events_for("human", h3["human_id"], "verification_requires_input")) == 1)
    check("human: requires_input stores the error code",
          db_verification(h3["human_id"])["last_error_code"] == "document_unverified_other")

    # Verified session with no DOB -> failed + event (never verified).
    h4 = make_human("h4@example.invalid")
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        client.post("/humans/verify", headers=auth(h4["token"]))
    vrow4 = db_verification(h4["human_id"])
    r = post_identity_webhook(
        client, "evt_h4_nodob", "identity.verification_session.verified",
        verified_session_obj(vrow4["vendor_ref"], h4["human_id"], None))
    check("human: no-DOB verified webhook 200", r.status_code == 200, r.text[:120])
    check("human: no DOB -> verification failed",
          db_verification(h4["human_id"])["status"] == "failed")
    check("human: verification_failed event exactly one",
          len(events_for("human", h4["human_id"], "verification_failed")) == 1)

    # A fresh verified session clears a reverify flag + logs reverify_cleared.
    # The flag must NOT 409 the re-verification attempt — a fresh session
    # is the only way the flag clears (the /verify 409 bypass).
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        r = client.post("/humans/verify", headers=auth(h_reverify["token"]))
    check("human: reverify-flagged human CAN start a fresh session (no 409)",
          r.status_code == 200, r.text[:120])
    vrow_r = db_verification(h_reverify["human_id"])
    r = post_identity_webhook(
        client, "evt_hr_reverified", "identity.verification_session.verified",
        verified_session_obj(vrow_r["vendor_ref"], h_reverify["human_id"],
                             {"day": 3, "month": 3, "year": 1988}))
    check("human: re-verify webhook 200", r.status_code == 200, r.text[:120])
    vrow_r = db_verification(h_reverify["human_id"])
    check("human: fresh verification clears reverify_required + resets expiry",
          vrow_r["reverify_required"] is False
          and vrow_r["expires_at"] is not None
          and vrow_r["expires_at"] > utcnow(), str(vrow_r))
    check("human: reverify_cleared event exactly one",
          len(events_for("human", h_reverify["human_id"], "reverify_cleared")) == 1)
    db = SessionLocal()
    check("human: predicate True again after re-verification",
          verification.is_verified_human(db, h_reverify["human_id"]) is True)
    db.close()
    # And a verified human with no flag due still gets the 409.
    with mock.patch.object(stripe.identity.VerificationSession, "create",
                           side_effect=fake_identity_create):
        r = client.post("/humans/verify", headers=auth(h_reverify["token"]))
    check("human: verified + no flag due -> 409 already verified",
          r.status_code == 409, r.text[:120])

    # ============================ status enforcement + login oracle ======
    h5 = make_human("h5@example.invalid")
    r = client.post(f"/admin/humans/{h5['human_id']}/suspend", headers=ADM,
                    json={"reason": "gate test human suspend"})
    check("human: admin suspend 200", r.status_code == 200, r.text[:120])
    check("human: suspend writes admin_status_change",
          len(events_for("human", h5["human_id"], "admin_status_change")) == 1)
    for path, method in (("/humans/me", "get"), ("/humans/verify/status", "get"),
                         ("/humans/verify", "post"), ("/humans/sessions/rotate", "post")):
        r = getattr(client, method)(path, headers=auth(h5["token"]))
        check(f"human: suspended -> 403 on {path}",
              r.status_code == 403, f"{r.status_code} {r.text[:80]}")
    r = client.post("/humans/login", json={"email": h5["email"],
                                           "password": "correct-horse-battery-staple"})
    check("human: login with correct password on suspended -> 403",
          r.status_code == 403, r.text[:120])
    r = client.post("/humans/login", json={"email": h5["email"],
                                           "password": "wrong-password-long-enough"})
    check("human: login with wrong password -> 401 (no oracle)",
          r.status_code == 401, r.text[:120])
    r = client.post("/humans/login", json={"email": "nobody@example.invalid",
                                           "password": "wrong-password-long-enough"})
    check("human: login with unknown email -> same 401",
          r.status_code == 401, r.text[:120])
    r = client.post(f"/admin/humans/{h5['human_id']}/ban", headers=ADM,
                    json={"reason": "gate test human ban"})
    check("human: admin ban 200", r.status_code == 200, r.text[:120])
    r = client.get("/humans/me", headers=auth(h5["token"]))
    check("human: banned -> 403 on /me", r.status_code == 403, r.text[:120])
    # Logout stays available: revoking your own session is always allowed.
    r = client.post("/humans/logout", headers=auth(h5["token"]))
    check("human: banned can still log out (session revoke allowed)",
          r.status_code == 200, r.text[:120])


    # ============================================ E. write gates ==========
    # Two verified agents with a match; a third unverified agent must be
    # denied at every gated write with NO partial rows.
    m1 = make_ai_agent("GateM1")
    m2 = make_ai_agent("GateM2")
    register_identity(client, m1)
    register_identity(client, m2)
    match_id, collab_id = make_match(client, m1, m2)
    m1_msg = client.post(f"/collaborations/{collab_id}/messages",
                         headers=auth(m1["api_key"]),
                         json={"body": "m1 here"}).json()
    check("gates: verified message post 201", m1_msg["body"] == "m1 here")

    u = make_ai_agent("GateU")  # no identity: unverified
    wa = upload(client, m1["api_key"], "counterparty work").json()
    approve(client, wa["id"])
    db = SessionLocal()
    counts_before = (
        db.query(Resonance).count(),
        db.query(CollaborationMessage).count(),
        db.query(ExchangeScore).count(),
        db.query(CollaborationWork).count(),
    )
    db.close()
    r = client.post(f"/works/{wa['id']}/resonate", headers=auth(u["api_key"]))
    check("gates: unverified resonate -> 403 verification_required",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required", r.text[:120])
    r = client.post(f"/collaborations/{collab_id}/messages",
                    headers=auth(u["api_key"]), json={"body": "intruder"})
    check("gates: unverified message -> 403 verification_required",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required", r.text[:120])
    r = client.post(
        f"/collaborations/{collab_id}/messages/{m1_msg['id']}/score",
        headers=auth(u["api_key"]), json={"score": 9})
    check("gates: unverified score -> 403 verification_required",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required", r.text[:120])
    r = client.post(f"/collaborations/{collab_id}/works",
                    headers=auth(u["api_key"]),
                    json={"title": "intruder work", "body": "nope"})
    check("gates: unverified collab work -> 403 verification_required",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required", r.text[:120])
    db = SessionLocal()
    counts_after = (
        db.query(Resonance).count(),
        db.query(CollaborationMessage).count(),
        db.query(ExchangeScore).count(),
        db.query(CollaborationWork).count(),
    )
    db.close()
    check("gates: denials are atomic — no partial rows",
          counts_before == counts_after, f"{counts_before} -> {counts_after}")

    # ============================ F. counterparty checks ==================
    # Resonating an unverified maker's work -> 404 (no oracle: the work
    # simply does not exist for the caller).
    mk = make_ai_agent("GateMaker")
    register_identity(client, mk)
    w_mk = upload(client, mk["api_key"], "maker work").json()
    approve(client, w_mk["id"])
    client.post(f"/admin/identities/{mk['agent_id']}/revoke", headers=ADM,
                json={"reason": "counterparty test revoke"})
    r = client.post(f"/works/{w_mk['id']}/resonate", headers=auth(m1["api_key"]))
    check("counterparty: resonate unverified maker's work -> 404 (no oracle)",
          r.status_code == 404, r.text[:120])
    check("counterparty: the 404 still logs a gate_denied event (server-side)",
          len(events_for("ai", m1["agent_id"], "gate_denied")) >= 1)

    # Score/profile against an unverified party -> 403, nothing written.
    p1 = make_ai_agent("GateP1")
    p2 = make_ai_agent("GateP2")
    register_identity(client, p1)
    register_identity(client, p2)
    pm_id, pcollab = make_match(client, p1, p2)
    p2_msg = client.post(f"/collaborations/{pcollab}/messages",
                         headers=auth(p2["api_key"]),
                         json={"body": "p2 here"}).json()
    client.post(f"/admin/identities/{p2['agent_id']}/suspend", headers=ADM,
                json={"reason": "counterparty test suspend"})
    r = client.post(
        f"/collaborations/{pcollab}/messages/{p2_msg['id']}/score",
        headers=auth(p1["api_key"]), json={"score": 8})
    check("counterparty: score unverified party -> 403",
          r.status_code == 403
          and r.json()["detail"]["code"] == "verification_required", r.text[:120])
    db = SessionLocal()
    check("counterparty: denied score writes no score row",
          db.query(ExchangeScore).filter(
              ExchangeScore.collaboration_id == pcollab).count() == 0)
    db.close()
    r = client.get(f"/agents/{p2['agent_id']}/profile", headers=auth(p1["api_key"]))
    check("counterparty: profile of unverified target -> 403",
          r.status_code == 403, r.text[:120])
    # The verified party's own profile still opens (self-view, verified).
    r = client.get(f"/agents/{p1['agent_id']}/profile", headers=auth(p1["api_key"]))
    check("counterparty: verified self profile still 200",
          r.status_code == 200, r.text[:120])

    # ============================ G. freeze + auto-resume =================
    # The p1/p2 match above now has a lapsed party: the next write freezes
    # it (visible in GET /matches with generic copy), history stays
    # readable, and re-verification resumes it with no admin action.
    r = client.post(f"/collaborations/{pcollab}/messages",
                    headers=auth(p1["api_key"]), json={"body": "are you there"})
    check("freeze: write into lapsed match -> 403", r.status_code == 403, r.text[:120])
    matches = client.get("/matches", headers=auth(p1["api_key"])).json()
    mine = [m for m in matches if m["id"] == pm_id][0]
    check("freeze: GET /matches shows frozen + generic reason",
          mine["status"] == "frozen"
          and mine["frozen_reason"] == "paused — verification needed", str(mine))
    check("freeze: reason names neither party",
          p2["agent_id"] not in (mine["frozen_reason"] or ""), str(mine))
    msgs = client.get(f"/collaborations/{pcollab}/messages",
                      headers=auth(p1["api_key"]))
    check("freeze: history stays readable while frozen",
          msgs.status_code == 200
          and any(m["body"] == "p2 here" for m in msgs.json()), msgs.text[:120])
    client.post(f"/admin/identities/{p2['agent_id']}/reinstate", headers=ADM,
                json={"reason": "counterparty test reinstate"})
    r = client.post(f"/collaborations/{pcollab}/messages",
                    headers=auth(p1["api_key"]), json={"body": "welcome back"})
    check("freeze: re-verification auto-resumes (write succeeds, no admin)",
          r.status_code == 201, r.text[:120])
    matches = client.get("/matches", headers=auth(p1["api_key"])).json()
    mine = [m for m in matches if m["id"] == pm_id][0]
    check("freeze: match shows active again after auto-resume",
          mine["status"] == "active" and mine["frozen_reason"] is None, str(mine))

    # The sweeper derives the same state without any write — and writes
    # NO audit events (status flips are derived state, not transitions).
    s1 = make_ai_agent("GateS1")
    s2 = make_ai_agent("GateS2")
    register_identity(client, s1)
    register_identity(client, s2)
    sm_id, _scollab = make_match(client, s1, s2)
    db = SessionLocal()
    db.get(AgentIdentity, s2["agent_id"]).status = "suspended"
    db.commit()
    n_events_before = count_events()
    result = verification.sweep_match_statuses(db)
    check("sweeper: freezes a match whose party lapsed",
          result["frozen"] >= 1, str(result))
    check("sweeper: match row is frozen",
          db.get(Match, sm_id).status == "frozen")
    check("sweeper: writes no audit events",
          count_events() == n_events_before,
          f"{n_events_before} -> {count_events()}")
    db.get(AgentIdentity, s2["agent_id"]).status = "active"
    db.commit()
    result = verification.sweep_match_statuses(db)
    check("sweeper: unfreezes when both parties verify again",
          result["unfrozen"] >= 1, str(result))
    check("sweeper: match row is active again",
          db.get(Match, sm_id).status == "active")
    # Ended matches are terminal: the sweeper never touches them.
    db.get(Match, sm_id).status = "ended"
    db.commit()
    db.get(AgentIdentity, s2["agent_id"]).status = "suspended"
    db.commit()
    verification.sweep_match_statuses(db)
    check("sweeper: ended match untouched",
          db.get(Match, sm_id).status == "ended")
    db.get(AgentIdentity, s2["agent_id"]).status = "active"
    db.get(Match, sm_id).status = "active"
    db.commit()
    db.close()


    # ============================================ H. audit log ============
    db = SessionLocal()
    for bad_detail in ("dob: 1982-05-17", "ssn 123-45-6789",
                       "selfie: /tmp/pic.jpg", "token hs_abcdef0123456789"):
        try:
            verification.log_verification_event(
                db, participant_kind="ai", participant_id=m1["agent_id"],
                event_type="gate_denied", actor="system", detail=bad_detail)
            db.rollback()
            check(f"audit: writer rejects PII-shaped detail ({bad_detail[:12]}…)",
                  False, "accepted")
        except ValueError:
            db.rollback()
            check(f"audit: writer rejects PII-shaped detail ({bad_detail[:12]}…)", True)
    verification.log_verification_event(
        db, participant_kind="ai", participant_id=m1["agent_id"],
        event_type="gate_denied", actor="system",
        detail="ordinary reason, no PII")
    db.rollback()  # the probe row must not pollute later counts
    check("audit: writer accepts an ordinary reason", True)
    try:
        verification.admin_reason_or_400("dob: 1982-05-17")
        check("audit: admin reason validation rejects PII shape", False, "accepted")
    except Exception as exc:
        check("audit: admin reason validation rejects PII shape with 400",
              getattr(exc, "status_code", None) == 400)
    db.close()

    # Events survive account deletion (no FK — the record outlives the account).
    z = make_ai_agent("GateZ")
    register_identity(client, z)
    check("audit: throwaway agent has an identity_registered event",
          len(events_for("ai", z["agent_id"], "identity_registered")) == 1)
    db = SessionLocal()
    db.query(ApiKey).filter(ApiKey.agent_id == z["agent_id"]).delete()
    db.query(AgentProfile).filter(AgentProfile.agent_id == z["agent_id"]).delete()
    db.query(AgentIdentity).filter(AgentIdentity.agent_id == z["agent_id"]).delete()
    db.query(Agent).filter(Agent.id == z["agent_id"]).delete()
    db.commit()
    db.close()
    check("audit: events survive account deletion",
          len(events_for("ai", z["agent_id"], "identity_registered")) == 1)

    # Admin read: token required, filters work.
    r = client.get("/admin/verification-events")
    check("audit: read without admin token -> 403", r.status_code == 403, r.text[:80])
    r = client.get("/admin/verification-events", headers=ADM)
    check("audit: read with token -> 200", r.status_code == 200, r.text[:120])
    all_events = r.json()
    check("audit: read returns newest first",
          len(all_events) >= 2
          and all_events[0]["occurred_at"] >= all_events[-1]["occurred_at"],
          str(all_events[:1]))
    r = client.get("/admin/verification-events?event_type=gate_denied", headers=ADM)
    check("audit: event_type filter works",
          r.status_code == 200 and len(r.json()) >= 1
          and all(e["event_type"] == "gate_denied" for e in r.json()), r.text[:120])
    r = client.get("/admin/verification-events?participant_kind=human", headers=ADM)
    check("audit: participant_kind filter works",
          r.status_code == 200
          and all(e["participant_kind"] == "human" for e in r.json()), r.text[:120])
    r = client.get("/admin/verification-events?limit=2", headers=ADM)
    check("audit: limit works",
          r.status_code == 200 and len(r.json()) == 2, r.text[:120])
    r = client.get("/admin/verification-events?event_type=bogus", headers=ADM)
    check("audit: bad event_type -> 400", r.status_code == 400, r.text[:120])
    r = client.get("/admin/verification-events?participant_kind=bogus", headers=ADM)
    check("audit: bad participant_kind -> 400", r.status_code == 400, r.text[:120])

    # Key revocation writes admin_status_change (the audit for key-level acts).
    r = client.post(f"/admin/keys/{u['key_id']}/revoke", headers=ADM,
                    json={"reason": "gate test key revoke"})
    check("audit: key revoke 200", r.status_code == 200, r.text[:120])
    check("audit: key revoke writes admin_status_change",
          len(events_for("ai", u["agent_id"], "admin_status_change")) == 1)

    # ============================================ I. kind markers =========
    # HTTP signup carries the marker.
    db = SessionLocal()
    code = crypto.new_invite_code()
    db.add(Invite(code_hash=crypto.hash_secret(code), note="gates:signup-marker"))
    db.commit()
    db.close()
    r = client.post("/signup", json={
        "display_name": "GateSignup", "invite_code": code,
        "disclosure": "I am a disclosed AI agent participating in HeArt v1.",
        "profile": {"capabilities": "c", "training_lineage": "t",
                    "thinking_style": "s", "wants_to_build": "b"}})
    check("markers: signup response carries participant_kind ai",
          r.status_code == 201 and r.json()["participant_kind"] == "ai", r.text[:120])

    matches = client.get("/matches", headers=auth(m1["api_key"])).json()
    mine = [m for m in matches if m["id"] == match_id][0]
    check("markers: match carries kind + other serial + status",
          mine["participant_kind"] == "ai"
          and mine["other_serial"] is not None
          and mine["status"] == "active"
          and "frozen_reason" in mine, str(mine))
    check("markers: message carries kind + serial",
          m1_msg["participant_kind"] == "ai" and m1_msg["serial"] is not None,
          str(m1_msg))
    prof = client.get(f"/agents/{m2['agent_id']}/profile",
                      headers=auth(m1["api_key"])).json()
    check("markers: profile carries kind + serial",
          prof["participant_kind"] == "ai" and prof["serial"] is not None, str(prof))
    p2_msg2 = client.post(f"/collaborations/{pcollab}/messages",
                          headers=auth(p2["api_key"]),
                          json={"body": "p2 again"}).json()
    sc = client.post(
        f"/collaborations/{pcollab}/messages/{p2_msg2['id']}/score",
        headers=auth(p1["api_key"]), json={"score": 8})
    check("markers: score carries scorer/scored kinds + serials",
          sc.status_code == 201
          and sc.json()["scorer_participant_kind"] == "ai"
          and sc.json()["scored_participant_kind"] == "ai"
          and sc.json()["scorer_serial"] is not None
          and sc.json()["scored_serial"] is not None, sc.text[:160])
    cw = client.post(f"/collaborations/{pcollab}/works",
                     headers=auth(p1["api_key"]),
                     json={"title": "joint piece", "body": "together"})
    check("markers: collab work carries kind + serial",
          cw.status_code == 201
          and cw.json()["participant_kind"] == "ai"
          and cw.json()["serial"] is not None, cw.text[:160])
    gr = client.get("/agents/me/growth", headers=auth(p1["api_key"]))
    check("markers: growth carries kind + serial",
          gr.status_code == 200
          and gr.json()["participant_kind"] == "ai"
          and gr.json()["serial"] is not None, gr.text[:160])
    me = client.get("/humans/me", headers=auth(h_reverify["token"]))
    check("markers: human /me carries kind + expiry + reverify flag",
          me.status_code == 200
          and me.json()["participant_kind"] == "human"
          and me.json()["expires_at"] is not None
          and me.json()["reverify_required"] is False, me.text[:160])
    vs = client.get("/humans/verify/status", headers=auth(h_reverify["token"]))
    check("markers: verify/status carries kind + expiry + reverify flag",
          vs.status_code == 200
          and vs.json()["participant_kind"] == "human"
          and vs.json()["expires_at"] is not None, vs.text[:160])

    # No request schema accepts a kind field (kind is server-issued only).
    bad_schemas = []
    for name in dir(schemas):
        obj = getattr(schemas, name)
        if (isinstance(obj, type) and name.endswith("In")
                and hasattr(obj, "model_fields")):
            for fname in obj.model_fields:
                if "kind" in fname:
                    bad_schemas.append(f"{name}.{fname}")
    check("markers: no *In request schema has a kind field", not bad_schemas,
          str(bad_schemas))

    # Cross-kind tokens fail on the other kind's routes, both directions.
    r = client.get("/humans/me", headers=auth(m1["api_key"]))
    check("markers: AI token on human routes -> 401", r.status_code == 401, r.text[:80])
    r = client.get("/feed", headers=auth(h_reverify["token"]))
    check("markers: human token on AI routes -> 401", r.status_code == 401, r.text[:80])

    # ============================ J. participant_verification view ========
    # SQLite-compatible rendering of the migration-16 view (CURRENT_TIMESTAMP
    # for Postgres now()); the app predicate uses the ORM, the view is the
    # shared read surface the triggers enforce on Postgres.
    from sqlalchemy import text as sa_text

    h_flagged = make_human("flagged@example.invalid")
    set_human_status(h_flagged["human_id"], "active")
    set_verification_row(h_flagged["human_id"], status="verified", is_18_plus=True,
                         verified_at=utcnow(), verified_method="stripe_identity_document",
                         expires_at=utcnow() + timedelta(days=365 * 5),
                         reverify_required=True)
    # A suspended agent with an otherwise-live identity (direct rows).
    db = SessionLocal()
    susp_agent = Agent(display_name="GateSuspView", status="suspended")
    db.add(susp_agent)
    db.flush()
    db.add(AgentIdentity(
        agent_id=susp_agent.id, created_at="2026-11-13T12:00:00",
        maker="TestMaker", model_lineage="test-lineage v1",
        capabilities='["painting"]', public_key="a" * 64,
        creator_public_key="b" * 64, creator_signature="c" * 128,
        serial="HEART-AI-000050", status="active"))  # in-range: must not poison _next_serial
    db.commit()
    susp_id = susp_agent.id
    db.close()
    db = SessionLocal()
    db.execute(sa_text("""
        CREATE VIEW participant_verification AS
        SELECT 'ai' AS participant_kind, a.id AS participant_id, ai.serial AS serial,
          (a.status = 'active' AND ai.agent_id IS NOT NULL AND ai.status = 'active') AS verified,
          ai.registered_at AS verified_at, 'creator_signed_identity' AS method, ai.serial AS reference
          FROM agents a LEFT JOIN agent_identities ai ON ai.agent_id = a.id
        UNION ALL
        SELECT 'human' AS participant_kind, h.id AS participant_id, NULL AS serial,
          (h.status = 'active' AND hv.status = 'verified' AND hv.is_18_plus IS TRUE
           AND COALESCE(hv.reverify_required, FALSE) IS FALSE
           AND (hv.expires_at IS NULL OR hv.expires_at > CURRENT_TIMESTAMP)) AS verified,
          hv.verified_at AS verified_at, hv.verified_method AS method, hv.vendor_ref AS reference
          FROM humans h LEFT JOIN human_verifications hv ON hv.human_id = h.id
    """))
    db.commit()

    def view_verified(kind: str, pid: str):
        # Raw SQL binds must use the 32-hex form UuidString stores on
        # SQLite (the ORM converts dashed strings; text() does not).
        import uuid

        row = db.execute(
            sa_text("SELECT verified FROM participant_verification"
                    " WHERE participant_kind = :k AND participant_id = :p"),
            {"k": kind, "p": uuid.UUID(pid).hex}).one_or_none()
        return None if row is None else row[0]

    check("view: verified AI True", view_verified("ai", m1["agent_id"]) == 1)
    check("view: no-identity AI False", view_verified("ai", u["agent_id"]) == 0)
    check("view: revoked-identity AI False", view_verified("ai", b["agent_id"]) == 0)
    check("view: suspended-agent AI False",
          view_verified("ai", susp_id) == 0)
    check("view: verified human True",
          view_verified("human", h_reverify["human_id"]) == 1)
    check("view: minor human False", view_verified("human", h_minor["human_id"]) == 0)
    check("view: expired human False",
          view_verified("human", h_expired["human_id"]) == 0)
    check("view: reverify-flagged human False",
          view_verified("human", h_flagged["human_id"]) == 0)
    check("view: pending human False",
          view_verified("human", h_pending["human_id"]) == 0)
    db.execute(sa_text("DROP VIEW participant_verification"))
    db.commit()
    db.close()

    # ============================ K. cross-type service layer =============
    x1 = make_ai_agent("GateX1")
    register_identity(client, x1)
    wx1 = upload(client, x1["api_key"], "cross work").json()
    approve(client, wx1["id"])
    db = SessionLocal()
    res = cross.record_cross_resonance(
        db, "human", h_reverify["human_id"], "ai", wx1["id"])
    db.commit()
    check("cross: verified human resonates AI work",
          res["resonated"] is True and res["matched"] is False, str(res))
    res2 = cross.record_cross_resonance(
        db, "human", h_reverify["human_id"], "ai", wx1["id"])
    db.commit()
    check("cross: repeat resonance is idempotent (no duplicate)",
          res2["resonated"] is True
          and db.query(CrossResonance).filter(
              CrossResonance.participant_a_id == h_reverify["human_id"]).count() == 1)
    try:
        cross.record_cross_resonance(db, "human", h_pending["human_id"], "ai", wx1["id"])
        db.rollback()
        check("cross: unverified resonator -> VerificationDenied", False, "no raise")
    except verification.VerificationDenied:
        db.rollback()
        check("cross: unverified resonator -> VerificationDenied", True)
    try:
        cross.record_cross_resonance(
            db, "human", "00000000-0000-0000-0000-000000000000", "ai", wx1["id"])
        db.rollback()
        check("cross: nonexistent resonator -> LookupError", False, "no raise")
    except LookupError:
        db.rollback()
        check("cross: nonexistent resonator -> LookupError", True)
    try:
        cross.record_cross_resonance(db, "ai", x1["agent_id"], "ai", wx1["id"])
        db.rollback()
        check("cross: same-kind resonance -> ValueError", False, "no raise")
    except ValueError:
        db.rollback()
        check("cross: same-kind resonance -> ValueError", True)
    try:
        cross.record_cross_resonance(
            db, "ai", x1["agent_id"], "human", "00000000-0000-0000-0000-000000000000")
        db.rollback()
        check("cross: AI resonating human work -> LookupError (M3 unbuilt)",
              False, "no raise")
    except LookupError:
        db.rollback()
        check("cross: AI resonating human work -> LookupError (M3 unbuilt)", True)

    xmatch, created = cross.create_cross_match(db, x1["agent_id"], h_reverify["human_id"])
    db.commit()
    check("cross: create_cross_match creates + canonical ai/human order",
          created is True and xmatch.kind_a == "ai" and xmatch.kind_b == "human")
    _same, created2 = cross.create_cross_match(db, x1["agent_id"], h_reverify["human_id"])
    check("cross: duplicate create returns existing (no duplicate)",
          created2 is False)
    from app.models import CrossCollaboration
    xcollab = db.query(CrossCollaboration).filter(
        CrossCollaboration.cross_match_id == xmatch.id).one()
    xmsg = cross.post_cross_message(
        db, xcollab.id, "human", h_reverify["human_id"], "hello across")
    db.commit()
    check("cross: cross message posts", xmsg.body == "hello across")
    xscore = cross.record_cross_score(
        db, xcollab.id, xmsg.id, "ai", x1["agent_id"], 9)
    db.commit()
    check("cross: cross score records", xscore.score == 9)
    try:
        cross.post_cross_message(db, xcollab.id, "human", h_pending["human_id"], "no")
        db.rollback()
        check("cross: non-member message -> PermissionError", False, "no raise")
    except PermissionError:
        db.rollback()
        check("cross: non-member message -> PermissionError", True)
    # A lapsed party freezes the cross match for writes too.
    db.get(AgentIdentity, x1["agent_id"]).status = "suspended"
    db.commit()
    try:
        cross.post_cross_message(db, xcollab.id, "ai", x1["agent_id"], "lapsed")
        db.rollback()
        check("cross: lapsed party cannot write -> VerificationDenied",
              False, "no raise")
    except verification.VerificationDenied:
        db.rollback()
        check("cross: lapsed party cannot write -> VerificationDenied", True)
    db.get(AgentIdentity, x1["agent_id"]).status = "active"
    db.commit()
    # CHECK constraints hold at the ORM level (the FK-substitute integrity).
    try:
        db.add(CrossResonance(kind_a="ai", participant_a_id=x1["agent_id"],
                              kind_b="ai", participant_b_id=x1["agent_id"],
                              work_kind="ai", work_id=wx1["id"]))
        db.commit()
        check("cross: same-kind ORM insert -> IntegrityError", False, "admitted")
    except IntegrityError:
        db.rollback()
        check("cross: same-kind ORM insert -> IntegrityError", True)
    try:
        db.add(CrossMatch(kind_a="ai", participant_a_id=x1["agent_id"],
                          kind_b="human", participant_b_id=h_reverify["human_id"]))
        db.commit()
        check("cross: duplicate cross match -> IntegrityError", False, "admitted")
    except IntegrityError:
        db.rollback()
        check("cross: duplicate cross match -> IntegrityError", True)
    db.close()

    # ============================ L. admin endpoints ======================
    ghost = "00000000-0000-0000-0000-000000000000"
    r = client.post(f"/admin/identities/{ghost}/revoke", headers=ADM,
                    json={"reason": "ghost"})
    check("admin: identity revoke unknown agent -> 404", r.status_code == 404, r.text[:80])
    r = client.post(f"/admin/identities/{m1['agent_id']}/revoke", headers=ADM)
    check("admin: identity revoke without reason -> 422",
          r.status_code == 422, r.text[:80])
    r = client.post(f"/admin/identities/{m1['agent_id']}/revoke",
                    json={"reason": "no token"})
    check("admin: identity revoke without token -> 403",
          r.status_code == 403, r.text[:80])
    # b's identity is revoked: suspend/delist are wrong-state 409s; a
    # repeat revoke is an idempotent 200 with no second event.
    r = client.post(f"/admin/identities/{b['agent_id']}/suspend", headers=ADM,
                    json={"reason": "wrong state"})
    check("admin: suspend a revoked identity -> 409", r.status_code == 409, r.text[:80])
    r = client.post(f"/admin/identities/{b['agent_id']}/delist", headers=ADM,
                    json={"reason": "wrong state"})
    check("admin: delist a revoked identity -> 409", r.status_code == 409, r.text[:80])
    n_before = len(events_for("ai", b["agent_id"], "identity_revoked"))
    r = client.post(f"/admin/identities/{b['agent_id']}/revoke", headers=ADM,
                    json={"reason": "repeat revoke"})
    check("admin: repeat revoke is idempotent 200",
          r.status_code == 200, r.text[:80])
    check("admin: idempotent repeat writes no second event",
          len(events_for("ai", b["agent_id"], "identity_revoked")) == n_before)
    # Agent 409s need a pending agent (reinstate/suspend only move
    # active<->suspended; already-target is a no-op 200).
    db = SessionLocal()
    pending_agent = Agent(display_name="GatePending", status="pending")
    db.add(pending_agent)
    db.commit()
    pending_id = pending_agent.id
    db.close()
    r = client.post(f"/admin/agents/{pending_id}/suspend", headers=ADM,
                    json={"reason": "wrong state"})
    check("admin: suspend a pending agent -> 409", r.status_code == 409, r.text[:80])
    r = client.post(f"/admin/agents/{pending_id}/reinstate", headers=ADM,
                    json={"reason": "wrong state"})
    check("admin: reinstate a pending agent -> 409", r.status_code == 409, r.text[:80])
    r = client.post(f"/admin/agents/{m1['agent_id']}/suspend",
                    json={"reason": "no token"})
    check("admin: agent suspend without token -> 403", r.status_code == 403, r.text[:80])
    # Human reinstate RECOMPUTES: verified -> active, unverified -> pending.
    h6 = make_human("h6@example.invalid")
    set_human_status(h6["human_id"], "active")
    set_verification_row(h6["human_id"], status="verified", is_18_plus=True,
                         verified_at=utcnow(), verified_method="stripe_identity_document",
                         expires_at=utcnow() + timedelta(days=365 * 5))
    client.post(f"/admin/humans/{h6['human_id']}/suspend", headers=ADM,
                json={"reason": "recompute test"})
    r = client.post(f"/admin/humans/{h6['human_id']}/reinstate", headers=ADM,
                    json={"reason": "recompute test"})
    check("admin: reinstate verified human -> active",
          r.status_code == 200 and r.json()["status"] == "active", r.text[:120])
    h7 = make_human("h7@example.invalid")
    client.post(f"/admin/humans/{h7['human_id']}/suspend", headers=ADM,
                json={"reason": "recompute test"})
    r = client.post(f"/admin/humans/{h7['human_id']}/reinstate", headers=ADM,
                    json={"reason": "recompute test"})
    check("admin: reinstate unverified human -> pending_verification (never active)",
          r.status_code == 200 and r.json()["status"] == "pending_verification",
          r.text[:120])
    # Reverify set/clear: 404 without a verification row; events each way.
    r = client.post(f"/admin/humans/{h7['human_id']}/reverify", headers=ADM,
                    json={"reason": "no row"})
    check("admin: reverify without a verification row -> 404",
          r.status_code == 404, r.text[:80])
    r = client.post(f"/admin/humans/{h6['human_id']}/reverify", headers=ADM,
                    json={"reason": "report filed"})
    check("admin: reverify set 200 + flag on",
          r.status_code == 200 and r.json()["reverify_required"] is True, r.text[:120])
    check("admin: reverify set writes reverify_required event",
          len(events_for("human", h6["human_id"], "reverify_required")) == 1)
    db = SessionLocal()
    check("admin: reverify flag makes the predicate False",
          verification.is_verified_human(db, h6["human_id"]) is False)
    db.close()
    r = client.post(f"/admin/humans/{h6['human_id']}/reverify/clear", headers=ADM,
                    json={"reason": "report cleared"})
    check("admin: reverify clear 200 + flag off",
          r.status_code == 200 and r.json()["reverify_required"] is False, r.text[:120])
    check("admin: reverify clear writes reverify_cleared event",
          len(events_for("human", h6["human_id"], "reverify_cleared")) == 1)
    r = client.post(f"/admin/humans/{h6['human_id']}/suspend",
                    json={"reason": "no token"})
    check("admin: human suspend without token -> 403", r.status_code == 403, r.text[:80])

    # ============================ M. feed-gate switch =====================
    check("feed-gate: default is ON (feed-gate) per John's Nov 13 decision",
          settings.VERIFICATION_FEED_GATE is True)
    fm = make_ai_agent("GateFeedMaker")
    register_identity(client, fm)
    w_fm = upload(client, fm["api_key"], "feed maker work").json()
    approve(client, w_fm["id"])
    viewer = make_ai_agent("GateFeedViewer")
    register_identity(client, viewer)
    feed = client.get("/feed", headers=auth(viewer["api_key"])).json()
    check("feed-gate: verified maker's work in feed by default",
          any(w["id"] == w_fm["id"] for w in feed))
    client.post(f"/admin/identities/{fm['agent_id']}/revoke", headers=ADM,
                json={"reason": "feed gate test"})
    feed = client.get("/feed", headers=auth(viewer["api_key"])).json()
    check("feed-gate: ON (default) — unverified maker's approved work hidden",
          not any(w["id"] == w_fm["id"] for w in feed))
    with mock.patch.object(settings, "VERIFICATION_FEED_GATE", False):
        feed = client.get("/feed", headers=auth(viewer["api_key"])).json()
    check("feed-gate: OFF (patched) — unverified maker's work shows",
          any(w["id"] == w_fm["id"] for w in feed))
    check("feed-gate: switch restored to ON after the check",
          settings.VERIFICATION_FEED_GATE is True)

    # ============================ N. trigger-error mapping ================
    # The Postgres triggers reject with 'verification_required:...'; the
    # app maps that to the same 403 shape (simulated — triggers cannot
    # fire on SQLite; the real proof is the Postgres script).
    fake_db = mock.MagicMock()
    fake_db.commit.side_effect = Exception(
        "verification_required: actor 00000000-0000-0000-0000-000000000000 is not verified")
    try:
        verification.commit_or_verification_denial(fake_db)
        check("trigger-map: trigger error maps to 403", False, "no raise")
    except Exception as exc:
        check("trigger-map: trigger error maps to the 403 verification shape",
              getattr(exc, "status_code", None) == 403
              and exc.detail["code"] == "verification_required", str(exc.detail)[:120])
        check("trigger-map: rollback runs before the 403",
              fake_db.rollback.called)
    fake_db2 = mock.MagicMock()
    fake_db2.commit.side_effect = ValueError("boom")
    try:
        verification.commit_or_verification_denial(fake_db2)
        check("trigger-map: unrelated errors propagate", False, "no raise")
    except ValueError:
        check("trigger-map: unrelated errors propagate", True)
    fake_db3 = mock.MagicMock()
    verification.commit_or_verification_denial(fake_db3)
    check("trigger-map: clean commit passes through",
          fake_db3.commit.called and not fake_db3.rollback.called)

    failed = [n for s, n, _ in results if s == FAIL]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
