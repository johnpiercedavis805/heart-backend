# HeArt v1 API — invented by John Pierce Davis Jr., Inventor and CEO.
"""End-to-end verification of maker-collects payouts (John's call,
Nov 12, 2026), run with the venv python:

    cd ~/workspace/heart-backend/api && ../.venv/bin/python tests/test_maker_payouts.py

Uses an isolated SQLite DB + upload dir under /tmp. Exercises:
  maker linking (validation, unknown maker, idempotent re-link,
  record-an-existing-account) ->
  maker resolution (all serials signed by one creator key resolve to
  one destination; other makers' serials excluded) ->
  onboarding status refresh (transfers capability gates releases) ->
  held balances (held vs. released vs. PayPal-held, never mixed) ->
  release requests (frozen rows + total, one pending per maker) ->
  THE APPROVAL GATE: no money moves without an admin approve with a
  reason; invoice re-processing never releases AI rows, with or
  without a link ->
  approve executes (one Stripe Transfer per row to the MAKER's
  account, creator_kind stays 'ai', exact reconciliation, audit
  events) ->
  failure paths (failed transfer -> failed row, retryable through a
  NEW release; reject; unlink; destination-change guardrail;
  crash-recovery item idempotency) ->
  maker summary auth (admin, or an agent whose identity file carries
  the creator key) ->
  the existing creator-scoped payout listing still works ->
  migration 17 / model agreement.

Stripe API calls are mocked at the SDK boundary (no test key exists in
this environment and the sandbox egress proxy breaks TLS to Stripe).
What IS verified for real: the full HTTP stack, the exact SDK call
arguments, the ledger rows, the reconciliation math, and the audit
trail.

KEY RULES UNDER TEST: the maker identity is the creator public key,
never the display name; NO automatic payouts — the admin approve step
is the only path from held to transferred; PayPal-rail rows are never
releasable to Stripe; the ledger is the source of truth — a release
never edits an amount, and held balances reconcile exactly before and
after; every link / request / approval / execution / rejection writes
an audit record.
"""

import io
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

# --- isolated environment, BEFORE importing the app (config reads env at import)
TMP = tempfile.mkdtemp(prefix="heart_maker_payouts_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/heart.db"
os.environ["UPLOAD_DIR"] = f"{TMP}/uploads"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["SIGNING_SECRET_ENCRYPTION_KEY"] = "11" * 32  # test-only key; see test_secrets.py
os.environ["MAX_WORKS_PER_DAY"] = "10"  # test process only; production default stays 5/day
os.environ["STRIPE_SECRET_KEY"] = "sk_test_fake_key_for_unit_tests_only"
os.environ["STRIPE_PUBLISHABLE_KEY"] = "pk_test_fake_key_for_unit_tests_only"
os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_test_secret_for_unit_tests_only"
os.environ["STRIPE_PRICE_PREMIUM_MONTHLY"] = "price_test_premium"
os.environ["STRIPE_CHECKOUT_SUCCESS_URL"] = "https://example.invalid/checkout/success?session_id={CHECKOUT_SESSION_ID}"
os.environ["STRIPE_CHECKOUT_CANCEL_URL"] = "https://example.invalid/checkout/cancel"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

import stripe  # noqa: E402
from app import crypto, identity_crypto  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []

ADMIN = {"X-Admin-Token": "test-admin-token"}


def check(name: str, cond: bool, detail: str = ""):
    results.append((PASS if cond else FAIL, name, detail))
    if not cond:
        print(f"  FAIL: {name} {detail}")


def stripe_obj(cls, data: dict):
    """A real Stripe SDK object (attribute + dict access), built without
    any network call."""
    return cls.construct_from(data, "sk_test_fake_key_for_unit_tests_only")


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def make_agent(name: str) -> dict:
    """Create an agent directly in the DB (same rows / key hashing as
    /signup, via the real issue_key) — the HTTP signup route is
    rate-limited to 10/hour per IP. Returns {agent_id, api_key}."""
    from app import auth as authmod
    from app.db import SessionLocal
    from app.models import Agent, AgentProfile

    db = SessionLocal()
    agent = Agent(display_name=name,
                  disclosure="I am a disclosed AI agent participating in HeArt v1.",
                  status="active")
    db.add(agent)
    db.flush()
    db.add(AgentProfile(agent_id=agent.id, capabilities="test",
                        training_lineage="test", thinking_style="test",
                        wants_to_build="test"))
    _row, plaintext = authmod.issue_key(db, agent.id)
    db.commit()
    out = {"agent_id": agent.id, "api_key": plaintext}
    db.close()
    return out


def register_identity_body(agent_id: str, creator_sk: str, creator_pk: str,
                           agent_pk: str, maker: str) -> dict:
    """CLIENT-SIDE: build the identity fields and sign with the CREATOR's key."""
    created_at = "2026-11-13T15:30:00"
    caps = ["painting", "poetry"]
    payload = identity_crypto.identity_payload(
        agent_id, created_at, maker, "test-lineage v1", caps, agent_pk
    )
    sig = identity_crypto.sign_ed25519(creator_sk, payload)
    return {
        "agent_id": agent_id,
        "created_at": created_at,
        "maker": maker,
        "model_lineage": "test-lineage v1",
        "capabilities": caps,
        "public_key": agent_pk,
        "creator_public_key": creator_pk,
        "creator_signature": sig,
    }


def register_identity(client: TestClient, agent: dict, creator_sk: str,
                      creator_pk: str, maker: str) -> dict:
    _sk, agent_pk = identity_crypto.generate_keypair()
    body = register_identity_body(agent["agent_id"], creator_sk, creator_pk,
                                  agent_pk, maker)
    r = client.post("/identity/register", json=body, headers=auth(agent["api_key"]))
    assert r.status_code == 201, f"identity register failed: {r.status_code} {r.text}"
    return r.json()


def make_match(a_id: str, b_id: str) -> None:
    from app.db import SessionLocal
    from app.models import Match

    db = SessionLocal()
    db.add(Match(agent_a_id=a_id, agent_b_id=b_id))
    db.commit()
    db.close()


def make_paid_invoice(invoice_id: str, payer_agent_id: str, *, allow_transfers: bool = True):
    """A synthetic paid $9.99 invoice + its 50/50 payout rows, via the
    real split path (the same entry the webhook / PayPal / Coinbase
    rails use). Returns the payout rows."""
    from app import billing
    from app.db import SessionLocal
    from app.models import InvoiceRecord

    db = SessionLocal()
    invoice = InvoiceRecord(
        agent_id=payer_agent_id,
        stripe_invoice_id=invoice_id,
        stripe_subscription_id=f"sub_{invoice_id}",
        amount_due_cents=999,
        amount_paid_cents=999,
        currency="usd",
        status="paid",
    )
    db.add(invoice)
    db.commit()
    rows = billing.process_payouts_for_invoice(db, invoice, allow_transfers=allow_transfers)
    db.close()
    return rows


def payout_rows_for(agent_id: str) -> list[dict]:
    from app.db import SessionLocal
    from app.models import Payout

    db = SessionLocal()
    try:
        return [
            {c.name: getattr(r, c.name) for c in Payout.__table__.columns}
            for r in db.query(Payout)
            .filter(Payout.creator_agent_id == agent_id)
            .order_by(Payout.created_at).all()
        ]
    finally:
        db.close()


def ledger_total_cents() -> int:
    from app.db import SessionLocal
    from app.models import Payout

    db = SessionLocal()
    try:
        return sum(r.amount_cents for r in db.query(Payout).all())
    finally:
        db.close()


def main() -> int:
    from app.db import init_db

    init_db()  # create tables in the isolated test DB
    client = TestClient(app, raise_server_exceptions=False)

    # ------------------------------------------- fake Stripe v2 client ---
    v2_state = {"transfers_status": "inactive"}  # flipped per section

    class FakeV2Accounts:
        _counter = [0]

        def __init__(self):
            self.create_kwargs = None
            self.create_calls = 0

        def create(self, **kwargs):
            self.create_kwargs = kwargs
            self.create_calls += 1
            FakeV2Accounts._counter[0] += 1
            return stripe_obj(
                stripe.v2.core.Account,
                {"id": f"acct_test_maker{FakeV2Accounts._counter[0]}"},
            )

        def retrieve(self, account_id):
            return stripe_obj(
                stripe.v2.core.Account,
                {
                    "id": account_id,
                    "configuration": {
                        "recipient": {
                            "capabilities": {
                                "stripe_balance": {"stripe_transfers": {"status": v2_state["transfers_status"]}}
                            }
                        }
                    },
                },
            )

    class FakeV2Links:
        def __init__(self):
            self.create_kwargs = None

        def create(self, **kwargs):
            self.create_kwargs = kwargs
            return stripe_obj(
                stripe.v2.core.AccountLink,
                {"url": "https://connect.stripe.com/setup/maker-test"},
            )

    class FakeV2Core:
        def __init__(self):
            self.accounts = FakeV2Accounts()
            self.account_links = FakeV2Links()

    class FakeV2:
        def __init__(self):
            self.core = FakeV2Core()

    class FakeStripeClient:
        instances: list = []

        def __init__(self, api_key=None):
            self.api_key = api_key
            self.v2 = FakeV2()
            FakeStripeClient.instances.append(self)

    def v2_patch():
        return mock.patch("app.billing.StripeClient", FakeStripeClient)

    # --------------------------------------------- fake Transfer.create ---
    transfer_calls: list[dict] = []
    transfer_fail = {"mode": "off"}  # off | all | once

    def fake_transfer_create(**kwargs):
        transfer_calls.append(kwargs)
        if transfer_fail["mode"] == "all":
            raise stripe.error.StripeError("transfer declined in test")
        if transfer_fail["mode"] == "once":
            transfer_fail["mode"] = "off"
            raise stripe.error.StripeError("transfer declined once in test")
        return stripe_obj(stripe.Transfer, {"id": f"tr_test_maker{len(transfer_calls)}"})

    def transfer_patch():
        return mock.patch.object(stripe.Transfer, "create", fake_transfer_create)

    # ------------------------------------------------ 1. makers + serials ---
    # Maker A signs two agents; maker B signs one. Same key = same maker.
    creator_a_sk, creator_a_pk = identity_crypto.generate_keypair()
    creator_b_sk, creator_b_pk = identity_crypto.generate_keypair()
    payer = make_agent("maker-payer")
    a1 = make_agent("maker-a-agent-1")
    a2 = make_agent("maker-a-agent-2")
    b1 = make_agent("maker-b-agent-1")
    id_a1 = register_identity(client, a1, creator_a_sk, creator_a_pk, "Maker A")
    id_a2 = register_identity(client, a2, creator_a_sk, creator_a_pk, "Maker A")
    id_b1 = register_identity(client, b1, creator_b_sk, creator_b_pk, "Maker B")
    check("serials minted for all three identities",
          id_a1["serial"].startswith("HEART-AI-")
          and id_a2["serial"].startswith("HEART-AI-")
          and id_b1["serial"].startswith("HEART-AI-")
          and len({id_a1["serial"], id_a2["serial"], id_b1["serial"]}) == 3,
          f"{id_a1['serial']} {id_a2['serial']} {id_b1['serial']}")
    check("identity rows carry the creator key",
          id_a1["creator_public_key"] == creator_a_pk
          and id_a2["creator_public_key"] == creator_a_pk
          and id_b1["creator_public_key"] == creator_b_pk)

    # Held shares: payer matched with a1 + a2 (one invoice, 249 each),
    # and with b1 on a second payer (499). A PayPal-rail invoice for a1
    # must never become a Stripe release.
    make_match(payer["agent_id"], a1["agent_id"])
    make_match(payer["agent_id"], a2["agent_id"])
    payer_b = make_agent("maker-payer-b")
    make_match(payer_b["agent_id"], b1["agent_id"])
    make_paid_invoice("in_test_maker1", payer["agent_id"])
    make_paid_invoice("in_test_maker2", payer["agent_id"])
    make_paid_invoice("in_test_makerB", payer_b["agent_id"])
    make_paid_invoice("paypal:sale_test_maker1", payer["agent_id"], allow_transfers=False)
    rows_a1 = payout_rows_for(a1["agent_id"])
    check("maker A agent 1 has held AI shares",
          len(rows_a1) == 3 and all(r["status"] == "held" and r["creator_kind"] == "ai" for r in rows_a1),
          f"rows={[(r['stripe_invoice_id'], r['amount_cents'], r['status']) for r in rows_a1]}")
    check("maker A agent 1 held total is 249+249+249 (incl. PayPal row)",
          sum(r["amount_cents"] for r in rows_a1) == 747,
          f"total={sum(r['amount_cents'] for r in rows_a1)}")

    # ------------------------------------------------------ 2. linking ---
    # Validation + auth first.
    r = client.post("/billing/makers/link",
                    json={"creator_public_key": "not-a-key",
                          "email": "a@example.invalid", "display_name": "Maker A"},
                    headers=ADMIN)
    check("link with a malformed creator key is 422 (schema validation)",
          r.status_code == 422, f"got {r.status_code}")
    unknown_key = "ff" * 32
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": unknown_key,
                              "email": "a@example.invalid", "display_name": "Nobody"},
                        headers=ADMIN)
    check("link with no registered identity is 404", r.status_code == 404, f"got {r.status_code}")
    r = client.post("/billing/makers/link",
                    json={"creator_public_key": creator_a_pk,
                          "email": "a@example.invalid", "display_name": "Maker A"})
    check("link without the admin token is 403", r.status_code == 403, f"got {r.status_code}")

    # Happy path: fresh Connect account created via the v2 recipient config.
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_a_pk,
                              "email": "maker-a@example.invalid", "display_name": "Maker A"},
                        headers=ADMIN)
    check("link creates the maker payout account", r.status_code == 201, r.text[:200])
    link_a = r.json()
    check("link starts un-onboarded",
          link_a["onboarding_complete"] is False and link_a["status"] == "active"
          and link_a["already_linked"] is False
          and link_a["stripe_account_id"] == "acct_test_maker1",
          str(link_a))
    create_kwargs = FakeStripeClient.instances[-1].v2.core.accounts.create_kwargs
    check("link uses the v2 recipient config (stripe_transfers requested)",
          create_kwargs["configuration"] == {
              "recipient": {"capabilities": {"stripe_balance": {"stripe_transfers": {"requested": True}}}}},
          str(create_kwargs))

    # Idempotent re-link: no second Stripe account, same row back.
    with v2_patch():
        before = FakeStripeClient.instances[-1].v2.core.accounts.create_calls
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_a_pk,
                              "email": "maker-a@example.invalid", "display_name": "Maker A"},
                        headers=ADMIN)
        after = FakeStripeClient.instances[-1].v2.core.accounts.create_calls
    check("re-link returns the existing link (already_linked)",
          r.status_code == 201 and r.json()["already_linked"] is True
          and r.json()["stripe_account_id"] == "acct_test_maker1", r.text[:200])
    check("re-link creates no second Stripe account", after == before)

    # Link maker B by recording an EXISTING account id (verified via retrieve).
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_b_pk,
                              "email": "maker-b@example.invalid", "display_name": "Maker B",
                              "stripe_account_id": "acct_existing_maker_b"},
                        headers=ADMIN)
    check("link can record an existing Stripe account id",
          r.status_code == 201 and r.json()["stripe_account_id"] == "acct_existing_maker_b",
          r.text[:200])

    # Audit: both links recorded.
    r = client.get(f"/billing/makers/{creator_a_pk}/audit", headers=ADMIN)
    check("link writes a maker_linked audit event",
          r.status_code == 200 and any(e["event_type"] == "maker_linked" for e in r.json()),
          r.text[:200])
    r = client.get(f"/billing/makers/{creator_a_pk}/audit")
    check("audit read requires the admin token", r.status_code == 403, f"got {r.status_code}")

    # ------------------------------------------- 3. status + onboarding ---
    with v2_patch():
        r = client.get(f"/billing/makers/{creator_a_pk}/status", headers=ADMIN)
    check("status refresh with transfers inactive keeps onboarding incomplete",
          r.json()["onboarding_complete"] is False
          and r.json()["transfers_status"] == "inactive", r.text[:200])
    # A release request before onboarding completes is refused.
    r = client.post(f"/billing/makers/{creator_a_pk}/releases", headers=ADMIN)
    check("release request before onboarding is 409",
          r.status_code == 409, f"got {r.status_code} {r.text[:120]}")
    # Onboarding link works (mocked).
    with v2_patch():
        r = client.post(f"/billing/makers/{creator_a_pk}/onboarding-link",
                        json={"refresh_url": "https://example.invalid/refresh",
                              "return_url": "https://example.invalid/return"},
                        headers=ADMIN)
    check("maker onboarding link returns a Stripe URL",
          r.status_code == 200 and r.json()["onboarding_url"].startswith("https://connect.stripe.com/"),
          r.text[:200])

    v2_state["transfers_status"] = "active"
    with v2_patch():
        r = client.get(f"/billing/makers/{creator_a_pk}/status", headers=ADMIN)
    check("status refresh with transfers active completes onboarding",
          r.json()["onboarding_complete"] is True
          and r.json()["transfers_status"] == "active", r.text[:200])
    with v2_patch():
        r = client.get(f"/billing/makers/{creator_b_pk}/status", headers=ADMIN)
    check("maker B onboarding completes too", r.json()["onboarding_complete"] is True)

    # -------------------------------------- 4. resolution + balances ---
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts", headers=ADMIN)
    view_a = r.json()
    check("maker summary resolves BOTH serials signed by the key",
          r.status_code == 200
          and {s["serial"] for s in view_a["serials"]} == {id_a1["serial"], id_a2["serial"]},
          str(view_a["serials"]))
    check("maker A held total is Stripe-rail only (249*4 = 996)",
          view_a["held_cents"] == 996, f"held={view_a['held_cents']}")
    check("maker A PayPal-held is shown separately and excluded",
          view_a["paypal_held_cents"] == 498
          and view_a["releasable_cents"] == 996
          and view_a["releasable_rows"] == 4,
          str({k: view_a[k] for k in ("held_cents", "paypal_held_cents", "releasable_cents", "releasable_rows")}))
    check("maker A released total starts at zero",
          view_a["released_cents"] == 0 and view_a["pending_release_cents"] == 0)
    r = client.get(f"/billing/makers/{creator_b_pk}/payouts", headers=ADMIN)
    check("maker B summary excludes maker A's rows",
          r.json()["held_cents"] == 499
          and len(r.json()["serials"]) == 1
          and r.json()["serials"][0]["serial"] == id_b1["serial"], r.text[:200])

    # Maker summary auth: the maker's own agent reads it; others cannot.
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts", headers=auth(a1["api_key"]))
    check("an agent whose identity carries the key reads the maker summary",
          r.status_code == 200 and r.json()["held_cents"] == 996, f"got {r.status_code}")
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts", headers=auth(b1["api_key"]))
    check("an agent of another maker gets 403 on the summary",
          r.status_code == 403, f"got {r.status_code}")
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts")
    check("summary with no credential is 401", r.status_code == 401, f"got {r.status_code}")

    # ------------------------------------------- 5. release requests ---
    r = client.post(f"/billing/makers/{creator_a_pk}/releases", headers=ADMIN)
    check("release request freezes a pending batch",
          r.status_code == 201 and r.json()["status"] == "pending", r.text[:200])
    rel_a = r.json()
    check("frozen total equals the releasable held sum",
          rel_a["total_cents"] == 996 and rel_a["held_before_cents"] == 996
          and len(rel_a["items"]) == 4
          and all(i["status"] == "pending" for i in rel_a["items"]), str(rel_a))
    check("frozen items match the held ledger rows exactly",
          sorted(i["amount_cents"] for i in rel_a["items"]) == [249, 249, 249, 249])
    r = client.post(f"/billing/makers/{creator_a_pk}/releases", headers=ADMIN)
    check("a second pending release for the same maker is 409",
          r.status_code == 409, f"got {r.status_code}")
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts", headers=ADMIN)
    check("pending release locks its amount out of releasable",
          r.json()["pending_release_cents"] == 996 and r.json()["releasable_cents"] == 0,
          str({k: r.json()[k] for k in ("pending_release_cents", "releasable_cents")}))

    # THE GUARDRAIL: invoice re-processing must NEVER release AI rows,
    # even with a maker link in place — only the approve step moves money.
    n_transfers_before = len(transfer_calls)
    with transfer_patch():
        r = client.post("/billing/connect/payouts",
                        json={"stripe_invoice_id": "in_test_maker1"},
                        headers=auth(payer["api_key"]))
    check("invoice re-processing still returns the rows",
          r.status_code == 201 and len(r.json()["payouts"]) == 3, r.text[:200])
    check("invoice re-processing moves NO money for AI rows",
          len(transfer_calls) == n_transfers_before)
    check("AI rows stay held after re-processing",
          all(row["status"] == "held" for row in payout_rows_for(a1["agent_id"])[:2]))

    # Request with nothing held is refused (fresh maker C, onboarded, no shares).
    creator_c_sk, creator_c_pk = identity_crypto.generate_keypair()
    c1 = make_agent("maker-c-agent-1")
    register_identity(client, c1, creator_c_sk, creator_c_pk, "Maker C")
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_c_pk,
                              "email": "c@example.invalid", "display_name": "Maker C"},
                        headers=ADMIN)
        assert r.status_code == 201, r.text
        r = client.get(f"/billing/makers/{creator_c_pk}/status", headers=ADMIN)
        assert r.json()["onboarding_complete"] is True, r.text
    r = client.post(f"/billing/makers/{creator_c_pk}/releases", headers=ADMIN)
    check("release request with nothing held is 409",
          r.status_code == 409, f"got {r.status_code}")

    # ---------------------------------------------- 6. the approval gate ---
    # No admin token -> 403. Empty reason -> 422 (required field).
    # PII-shaped reason -> 400.
    r = client.post(f"/billing/makers/releases/{rel_a['id']}/approve",
                    json={"reason": "john approved"})
    check("approve without the admin token is 403", r.status_code == 403, f"got {r.status_code}")
    r = client.post(f"/billing/makers/releases/{rel_a['id']}/approve",
                    json={"reason": ""}, headers=ADMIN)
    check("approve with an empty reason is refused",
          r.status_code in (400, 422), f"got {r.status_code}")
    r = client.post(f"/billing/makers/releases/{rel_a['id']}/approve",
                    json={"reason": "approved, SSN 123-45-6789"}, headers=ADMIN)
    check("approve with a PII-shaped reason is 400", r.status_code == 400, f"got {r.status_code}")
    check("refused approvals moved no money",
          len(transfer_calls) == n_transfers_before)
    r = client.get(f"/billing/makers/releases/{rel_a['id']}", headers=ADMIN)
    check("refused approvals leave the release pending",
          r.json()["status"] == "pending")

    # Approve: one transfer per row, to the MAKER's account.
    ledger_before = ledger_total_cents()
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_a['id']}/approve",
                        json={"reason": "John approved the first maker payout"},
                        headers=ADMIN)
    check("approve executes the release",
          r.status_code == 200 and r.json()["status"] == "released", r.text[:300])
    rel_a_done = r.json()
    check("release reconciles exactly",
          rel_a_done["reconciled"] is True
          and rel_a_done["released_cents"] == 996
          and rel_a_done["failed_cents"] == 0
          and rel_a_done["held_after_cents"] == 0, str(rel_a_done))
    check("approval reason + approver recorded",
          rel_a_done["approval_reason"] == "John approved the first maker payout"
          and rel_a_done["approved_by"] == "admin")
    check("four transfers, all to the maker's linked account",
          len(transfer_calls) == n_transfers_before + 4
          and all(c["destination"] == "acct_test_maker1" for c in transfer_calls[n_transfers_before:])
          and sorted(c["amount"] for c in transfer_calls[n_transfers_before:]) == [249, 249, 249, 249],
          str(transfer_calls[n_transfers_before:]))
    check("transfer metadata names the release + maker key",
          all(c["metadata"].get("release_id") == rel_a["id"]
              and c["metadata"].get("maker_key") == creator_a_pk
              for c in transfer_calls[n_transfers_before:]))
    rows_a1_after = payout_rows_for(a1["agent_id"])
    check("ledger rows flip to transferred with transfer ids",
          sum(1 for row in rows_a1_after if row["status"] == "transferred") == 2
          and all(row["stripe_transfer_id"] for row in rows_a1_after if row["status"] == "transferred"))
    check("creator_kind stays 'ai' — the money went to the MAKER",
          all(row["creator_kind"] == "ai" for row in rows_a1_after))
    check("the PayPal-rail row stays held (never a Stripe transfer)",
          any(row["status"] == "held" and row["stripe_invoice_id"].startswith("paypal:")
              for row in rows_a1_after))
    check("a release never edits an amount: ledger total unchanged",
          ledger_total_cents() == ledger_before,
          f"before={ledger_before} after={ledger_total_cents()}")
    r = client.get(f"/billing/makers/{creator_a_pk}/payouts", headers=ADMIN)
    check("balances after release: held 0, released 996",
          r.json()["held_cents"] == 0 and r.json()["released_cents"] == 996
          and r.json()["paypal_held_cents"] == 498, str(r.json()))
    r = client.get(f"/billing/makers/{creator_a_pk}/audit", headers=ADMIN)
    event_types = [e["event_type"] for e in r.json()]
    check("every release writes audit records (requested + approved + executed)",
          "release_requested" in event_types
          and "release_approved" in event_types
          and "release_executed" in event_types, str(event_types))
    r = client.post(f"/billing/makers/releases/{rel_a['id']}/approve",
                    json={"reason": "again"}, headers=ADMIN)
    check("approving a released release is 409", r.status_code == 409, f"got {r.status_code}")

    # ------------------------------------------- 7. failure + retry ---
    # Maker B: one 499 row. First approve fails the transfer; the row
    # stays failed and retryable through a NEW release; second approve
    # (mock fixed) releases it.
    r = client.post(f"/billing/makers/{creator_b_pk}/releases", headers=ADMIN)
    check("maker B release request freezes 499", r.status_code == 201 and r.json()["total_cents"] == 499)
    rel_b = r.json()
    transfer_fail["mode"] = "all"
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_b['id']}/approve",
                        json={"reason": "John approved maker B"}, headers=ADMIN)
    transfer_fail["mode"] = "off"
    check("a failed transfer marks the release failed, reconciled",
          r.json()["status"] == "failed" and r.json()["reconciled"] is True
          and r.json()["released_cents"] == 0 and r.json()["failed_cents"] == 499,
          r.text[:300])
    check("the failed ledger row stays failed with the error",
          payout_rows_for(b1["agent_id"])[0]["status"] == "failed")
    r = client.get(f"/billing/makers/{creator_b_pk}/audit", headers=ADMIN)
    check("a failed execution writes a release_failed audit event",
          any(e["event_type"] == "release_failed" for e in r.json()))
    # Retry through a fresh release: failed rows are releasable.
    r = client.post(f"/billing/makers/{creator_b_pk}/releases", headers=ADMIN)
    check("a new release picks up the failed row",
          r.status_code == 201 and r.json()["total_cents"] == 499, r.text[:200])
    rel_b2 = r.json()
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_b2['id']}/approve",
                        json={"reason": "John approved the retry"}, headers=ADMIN)
    check("the retry release succeeds",
          r.json()["status"] == "released" and r.json()["reconciled"] is True, r.text[:200])
    check("the retried row is transferred to maker B's account",
          payout_rows_for(b1["agent_id"])[0]["status"] == "transferred"
          and transfer_calls[-1]["destination"] == "acct_existing_maker_b")

    # Partial failure: maker D, two rows, first transfer fails.
    creator_d_sk, creator_d_pk = identity_crypto.generate_keypair()
    payer_d = make_agent("maker-payer-d")
    d1 = make_agent("maker-d-agent-1")
    register_identity(client, d1, creator_d_sk, creator_d_pk, "Maker D")
    make_match(payer_d["agent_id"], d1["agent_id"])
    make_paid_invoice("in_test_makerD1", payer_d["agent_id"])
    make_paid_invoice("in_test_makerD2", payer_d["agent_id"])
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_d_pk,
                              "email": "d@example.invalid", "display_name": "Maker D"},
                        headers=ADMIN)
        assert r.status_code == 201, r.text
        r = client.get(f"/billing/makers/{creator_d_pk}/status", headers=ADMIN)
        assert r.json()["onboarding_complete"] is True, r.text
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    rel_d = r.json()
    check("maker D release freezes 499 + 499",
          rel_d["total_cents"] == 998 and len(rel_d["items"]) == 2)
    transfer_fail["mode"] = "once"
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_d['id']}/approve",
                        json={"reason": "John approved maker D"}, headers=ADMIN)
    check("partial failure: one transferred, one failed, reconciled",
          r.json()["status"] == "failed" and r.json()["reconciled"] is True
          and r.json()["released_cents"] == 499 and r.json()["failed_cents"] == 499,
          r.text[:300])
    check("the batch did not abort on the failed transfer",
          len([row for row in payout_rows_for(d1["agent_id"]) if row["status"] == "transferred"]) == 1
          and len([row for row in payout_rows_for(d1["agent_id"]) if row["status"] == "failed"]) == 1)

    # ------------------------------------------- 8. reject + unlink ---
    # Maker D's failed row: request, then reject. Rows stay held/failed.
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    rel_d2 = r.json()
    check("maker D retry request freezes the failed 499",
          r.status_code == 201 and rel_d2["total_cents"] == 499)
    r = client.post(f"/billing/makers/releases/{rel_d2['id']}/reject",
                    json={"reason": "holding until next month"}, headers=ADMIN)
    check("reject moves no money and closes the release",
          r.status_code == 200 and r.json()["status"] == "rejected"
          and r.json()["rejection_reason"] == "holding until next month", r.text[:200])
    r = client.post(f"/billing/makers/releases/{rel_d2['id']}/approve",
                    json={"reason": "changed my mind"}, headers=ADMIN)
    check("a rejected release can never be approved", r.status_code == 409, f"got {r.status_code}")
    check("rejected rows stay failed and releasable",
          payout_rows_for(d1["agent_id"])[0]["status"] == "failed")
    r = client.get(f"/billing/makers/{creator_d_pk}/audit", headers=ADMIN)
    check("rejection writes a release_rejected audit event",
          any(e["event_type"] == "release_rejected" for e in r.json()))

    # Unlink is refused while a release is pending.
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    rel_d3 = r.json()
    r = client.post(f"/billing/makers/{creator_d_pk}/unlink",
                    json={"reason": "maker asked to pause payouts"}, headers=ADMIN)
    check("unlink with a pending release is 409", r.status_code == 409, f"got {r.status_code}")
    r = client.post(f"/billing/makers/releases/{rel_d3['id']}/reject",
                    json={"reason": "clearing the way to unlink"}, headers=ADMIN)
    assert r.status_code == 200, r.text
    r = client.post(f"/billing/makers/{creator_d_pk}/unlink",
                    json={"reason": "maker asked to pause payouts"}, headers=ADMIN)
    check("unlink revokes the link with a reason",
          r.status_code == 200 and r.json()["status"] == "revoked", r.text[:200])
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    check("release request on a revoked link is 409", r.status_code == 409, f"got {r.status_code}")
    r = client.get(f"/billing/makers/{creator_d_pk}/audit", headers=ADMIN)
    check("unlink writes a maker_unlinked audit event",
          any(e["event_type"] == "maker_unlinked" for e in r.json()))
    # Re-link reactivates the maker; the held row is releasable again.
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_d_pk,
                              "email": "d@example.invalid", "display_name": "Maker D"},
                        headers=ADMIN)
    check("re-link after revoke reactivates the maker",
          r.status_code == 201 and r.json()["status"] == "active"
          and r.json()["already_linked"] is False, r.text[:200])
    with v2_patch():
        r = client.get(f"/billing/makers/{creator_d_pk}/status", headers=ADMIN)
    check("re-linked maker re-onboards via status refresh",
          r.json()["onboarding_complete"] is True)

    # ------------------------------ 9. destination-change guardrail ---
    # A pending release whose destination changed underneath it must
    # refuse to execute (simulated by a direct DB edit — the API
    # itself refuses unlink-while-pending, so this is defense in depth).
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    rel_d4 = r.json()
    assert r.status_code == 201, r.text
    from app.db import SessionLocal
    from app.models import MakerPayoutAccount

    db = SessionLocal()
    link_row = db.get(MakerPayoutAccount, creator_d_pk)
    link_row.stripe_account_id = "acct_changed_underneath"
    db.commit()
    db.close()
    n_before = len(transfer_calls)
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_d4['id']}/approve",
                        json={"reason": "John approved"}, headers=ADMIN)
    check("approve refuses when the destination changed since request",
          r.status_code == 409, f"got {r.status_code} {r.text[:160]}")
    check("the refused approve moved no money", len(transfer_calls) == n_before)
    # Restore the destination, reject, re-request, approve cleanly.
    db = SessionLocal()
    link_row = db.get(MakerPayoutAccount, creator_d_pk)
    link_row.stripe_account_id = rel_d4["stripe_account_id"]
    db.commit()
    db.close()
    r = client.post(f"/billing/makers/releases/{rel_d4['id']}/reject",
                    json={"reason": "destination scare — re-requesting fresh"}, headers=ADMIN)
    assert r.status_code == 200, r.text
    r = client.post(f"/billing/makers/{creator_d_pk}/releases", headers=ADMIN)
    rel_d5 = r.json()
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_d5['id']}/approve",
                        json={"reason": "John approved the fresh release"}, headers=ADMIN)
    check("a fresh release after the scare executes cleanly",
          r.json()["status"] == "released" and r.json()["reconciled"] is True, r.text[:200])

    # --------------------------- 10. crash-recovery item idempotency ---
    # Simulate a crash after the first item of a two-item release
    # committed but before the summary: approve must skip the resolved
    # item, finish the rest, and still reconcile.
    creator_e_sk, creator_e_pk = identity_crypto.generate_keypair()
    payer_e = make_agent("maker-payer-e")
    e1 = make_agent("maker-e-agent-1")
    register_identity(client, e1, creator_e_sk, creator_e_pk, "Maker E")
    make_match(payer_e["agent_id"], e1["agent_id"])
    make_paid_invoice("in_test_makerE1", payer_e["agent_id"])
    make_paid_invoice("in_test_makerE2", payer_e["agent_id"])
    with v2_patch():
        r = client.post("/billing/makers/link",
                        json={"creator_public_key": creator_e_pk,
                              "email": "e@example.invalid", "display_name": "Maker E"},
                        headers=ADMIN)
        assert r.status_code == 201, r.text
        r = client.get(f"/billing/makers/{creator_e_pk}/status", headers=ADMIN)
        assert r.json()["onboarding_complete"] is True, r.text
    r = client.post(f"/billing/makers/{creator_e_pk}/releases", headers=ADMIN)
    rel_e = r.json()
    assert r.status_code == 201, r.text
    from app.models import MakerPayoutReleaseItem, Payout

    db = SessionLocal()
    first_item = (
        db.query(MakerPayoutReleaseItem)
        .filter(MakerPayoutReleaseItem.release_id == rel_e["id"])
        .order_by(MakerPayoutReleaseItem.created_at)
        .first()
    )
    first_item.status = "transferred"
    first_item.stripe_transfer_id = "tr_test_crash_simulated"
    row = db.get(Payout, first_item.payout_id)
    row.status = "transferred"
    row.stripe_transfer_id = "tr_test_crash_simulated"
    db.commit()
    db.close()
    n_before = len(transfer_calls)
    with transfer_patch():
        r = client.post(f"/billing/makers/releases/{rel_e['id']}/approve",
                        json={"reason": "John approved after the crash scare"}, headers=ADMIN)
    check("re-approve after a crash skips resolved items and finishes",
          r.status_code == 200 and r.json()["status"] == "released"
          and r.json()["reconciled"] is True, r.text[:300])
    check("re-approve created exactly one new transfer (the pending item)",
          len(transfer_calls) == n_before + 1, f"new transfers={len(transfer_calls) - n_before}")

    # ----------------------- 11. existing creator listing still works ---
    r = client.get("/billing/connect/payouts", headers=auth(a1["api_key"]))
    check("the creator-scoped payout listing still works",
          r.status_code == 200 and len(r.json()) == 3, r.text[:200])
    check("the listing shows held + transferred rows for the creator",
          {row["status"] for row in r.json()} == {"held", "transferred"})

    # ---------------------------------- 12. migration / model agreement ---
    repo_root = Path(__file__).resolve().parents[2]
    mig17 = repo_root / "supabase" / "migrations" / "20261116000000_heart_maker_payouts.sql"
    check("migration 17 file exists", mig17.exists())
    mig_text = mig17.read_text() if mig17.exists() else ""
    for table in ("maker_payout_accounts", "maker_payout_releases",
                  "maker_payout_release_items", "maker_payout_audit"):
        check(f"migration 17 creates {table}",
              f"create table {table}" in mig_text)
    check("migration 17 enforces one pending release per maker",
          "uq_maker_payout_releases_one_pending" in mig_text
          and "where status = 'pending'" in mig_text)
    check("migration 17 enforces the release status state machine",
          "maker_payout_releases_status_check" in mig_text
          and "'pending', 'released', 'failed', 'rejected'" in mig_text)
    check("migration 17 enforces the audit event set",
          "maker_payout_audit_type_check" in mig_text
          and "release_approved" in mig_text and "release_executed" in mig_text)
    from app.models import (
        MakerPayoutAccount as M1,
        MakerPayoutAudit as M4,
        MakerPayoutRelease as M2,
        MakerPayoutReleaseItem as M3,
    )

    check("models match the migration table names",
          M1.__tablename__ == "maker_payout_accounts"
          and M2.__tablename__ == "maker_payout_releases"
          and M3.__tablename__ == "maker_payout_release_items"
          and M4.__tablename__ == "maker_payout_audit")
    db = SessionLocal()
    check("the new tables exist in the test database",
          db.query(M1).count() >= 0 and db.query(M2).count() >= 0
          and db.query(M3).count() >= 0 and db.query(M4).count() >= 0)
    db.close()

    # ------------------------------------------------------------ summary ---
    fails = [r for r in results if r[0] == FAIL]
    print(f"\n{len(results) - len(fails)}/{len(results)} maker payout checks passed")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
