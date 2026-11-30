"""Phase 3: mock checkout + signed webhook, admin API access control."""

from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import update

import payments
from db import SessionLocal
from models import Role, User

PW = "correct horse battery"


def signup(client, name: str) -> int:
    client.cookies.clear()
    r = client.post("/api/auth/register", json={"username": name, "password": PW})
    assert r.status_code == 201, r.text
    return r.json()["user"]["id"] if "user" in r.json() else client.get("/api/auth/me").json()["id"]


def make_admin(client, name: str = "boss") -> int:
    uid = signup(client, name)
    with SessionLocal() as db:
        db.execute(update(User).where(User.id == uid).values(role=Role.admin))
        db.commit()
    return uid


def role_of(uid: int) -> str:
    with SessionLocal() as db:
        return db.get(User, uid).role.value


# ----------------------------------------------------------------- checkout
def test_checkout_success_upgrades_and_unlocks_tts(client):
    uid = signup(client, "alice")
    s = client.post("/api/billing/checkout", json={"plan": "paid"})
    assert s.status_code == 201
    sess = s.json()
    assert sess["status"] == "pending" and sess["amount"] > 0
    assert role_of(uid) == "free"  # creating a session alone changes nothing

    r = client.post("/api/billing/mock/complete", json={"session_id": sess["session_id"]})
    assert r.status_code == 200 and r.json()["status"] == "paid"
    assert role_of(uid) == "paid"
    assert client.get("/api/me/usage").json()["plan"]["role"] == "paid"

    again = client.post("/api/billing/mock/complete", json={"session_id": sess["session_id"]})
    assert again.status_code == 409
    assert client.post("/api/billing/checkout", json={}).status_code == 409


def test_checkout_failure_keeps_free(client):
    uid = signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    r = client.post("/api/billing/mock/complete", json={"session_id": sid, "outcome": "failure"})
    assert r.json()["status"] == "failed"
    assert role_of(uid) == "free"


def test_cannot_complete_someone_elses_session(client):
    signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    bob = signup(client, "bob")
    assert client.post("/api/billing/mock/complete", json={"session_id": sid}).status_code == 404
    assert client.get(f"/api/billing/checkout/{sid}").status_code == 404
    assert role_of(bob) == "free"


def test_cancel_downgrades(client):
    uid = signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    client.post("/api/billing/mock/complete", json={"session_id": sid})
    assert client.post("/api/billing/cancel").status_code == 200
    assert role_of(uid) == "free"
    assert client.post("/api/billing/cancel").status_code == 409


def test_mock_endpoint_can_be_disabled(client, monkeypatch):
    signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    monkeypatch.setattr(payments, "MOCK_PAYMENTS", False)
    assert client.post("/api/billing/mock/complete", json={"session_id": sid}).status_code == 404


# ----------------------------------------------------------------- webhook
def _event(sid: str, eid: str = "evt_1", etype: str = "checkout.completed") -> bytes:
    return json.dumps({"id": eid, "type": etype, "data": {"session_id": sid}}).encode()


def test_webhook_signed_event_upgrades_once(client):
    uid = signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    client.cookies.clear()  # webhooks carry no session cookie
    body = _event(sid)
    hdr = {payments.SIGNATURE_HEADER: payments.sign(body), "content-type": "application/json"}
    r = client.post("/api/billing/webhook", content=body, headers=hdr)
    assert r.status_code == 200 and r.json()["outcome"] == "paid"
    assert role_of(uid) == "paid"
    dup = client.post("/api/billing/webhook", content=body, headers=hdr)
    assert dup.json()["outcome"] == "duplicate"


@pytest.mark.parametrize("header", [
    None, "", "garbage", "t=1,v1=abc",
    lambda b: payments.sign(b, secret="wrong-secret"),
    lambda b: payments.sign(b, ts=int(time.time()) - 3600),  # stale -> replay rejected
])
def test_webhook_rejects_bad_signatures(client, header):
    uid = signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    body = _event(sid)
    h = header(body) if callable(header) else header
    headers = {payments.SIGNATURE_HEADER: h} if h is not None else {}
    r = client.post("/api/billing/webhook", content=body, headers=headers)
    assert r.status_code == 400
    assert role_of(uid) == "free"


def test_webhook_tampered_body_rejected(client):
    signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    sig = payments.sign(_event(sid, etype="checkout.failed"))
    r = client.post("/api/billing/webhook", content=_event(sid),
                    headers={payments.SIGNATURE_HEADER: sig})
    assert r.status_code == 400


# ----------------------------------------------------------------- admin
ADMIN_GETS = ["/api/admin/stats", "/api/admin/users", "/api/admin/usage", "/api/admin/payments"]


@pytest.mark.parametrize("path", ADMIN_GETS)
def test_admin_routes_need_admin(client, path):
    client.cookies.clear()
    assert client.get(path).status_code == 401
    signup(client, "alice")
    assert client.get(path).status_code == 403


def test_admin_manages_users(client):
    alice = signup(client, "alice")
    admin_id = make_admin(client)
    users = client.get("/api/admin/users").json()["users"]
    assert {u["username"] for u in users} == {"alice", "boss"}
    assert "password_hash" not in json.dumps(users)

    r = client.patch(f"/api/admin/users/{alice}", json={"role": "paid"})
    assert r.status_code == 200 and role_of(alice) == "paid"

    with SessionLocal() as db:
        db.execute(update(User).where(User.id == alice).values(credits_used=7))
        db.commit()
    assert client.post(f"/api/admin/users/{alice}/reset-credits").json()["credits_used"] == 0

    events = client.get(f"/api/admin/usage?user_id={alice}").json()["events"]
    assert {e["feature"] for e in events} >= {"admin_set_paid", "admin_reset"}

    # admins can't be promoted to/modified through the API
    assert client.patch(f"/api/admin/users/{alice}", json={"role": "admin"}).status_code == 422
    assert client.patch(f"/api/admin/users/{admin_id}", json={"role": "free"}).status_code == 403
    assert client.patch("/api/admin/users/99999", json={"role": "paid"}).status_code == 404


def test_admin_search_is_injection_safe(client):
    signup(client, "alice")
    make_admin(client)
    r = client.get("/api/admin/users", params={"q": "' OR 1=1 --"})
    assert r.status_code == 200 and r.json()["users"] == []


def test_admin_stats_counts_revenue(client):
    signup(client, "alice")
    sid = client.post("/api/billing/checkout", json={}).json()["session_id"]
    client.post("/api/billing/mock/complete", json={"session_id": sid})
    make_admin(client)
    s = client.get("/api/admin/stats").json()
    assert s["users"]["paid"] == 1 and s["users"]["admin"] == 1
    assert s["payments"]["paid"] == 1 and s["payments"]["revenue"] > 0
    assert client.get("/api/admin/payments").json()["payments"][0]["status"] == "paid"
