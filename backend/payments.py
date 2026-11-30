"""
Billing: checkout sessions and a payment-provider webhook — with a MOCK provider.

The flow mirrors Stripe/Razorpay so swapping in a real provider only touches the
marked spots:

  1. POST /api/billing/checkout        -> we create a pending Payment and return a
                                          checkout URL (real: the provider's hosted page)
  2. user "pays" on /checkout.html     -> POST /api/billing/mock/complete builds a
                                          signed event exactly like a provider would
  3. POST /api/billing/webhook         -> verify signature, process idempotently,
                                          flip the user's role to `paid`

The role only ever changes inside process_event(), i.e. after a verified event —
never directly from a browser request. The mock endpoint is disabled with
MOCK_PAYMENTS=false.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import auth
import plans
from db import get_db
from models import Payment, Role, UsageEvent, User

log = logging.getLogger("billing")

MOCK_PAYMENTS = os.getenv("MOCK_PAYMENTS", "true").lower() != "false"
SIGNATURE_HEADER = "X-Webhook-Signature"
SIGNATURE_TOLERANCE_S = 300
# Real provider: their webhook signing secret. Unset -> random per process (mock only).
_WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip() or secrets.token_urlsafe(32)


def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


# --------------------------------------------------------------------------
# Signatures (format: "t=<unix>,v1=<hex hmac-sha256 of '<t>.<body>'>", like Stripe)
# --------------------------------------------------------------------------
def sign(body: bytes, ts: int | None = None, secret: str | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new((secret or _WEBHOOK_SECRET).encode(), f"{ts}.".encode() + body, hashlib.sha256)
    return f"t={ts},v1={mac.hexdigest()}"


def verify(body: bytes, header: str | None, now: float | None = None) -> bool:
    if not header:
        return False
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts, given = int(parts["t"]), parts["v1"]
    except (ValueError, KeyError):
        return False
    if abs((now or time.time()) - ts) > SIGNATURE_TOLERANCE_S:
        return False  # replayed / stale
    expected = sign(body, ts).split("v1=", 1)[1]
    return hmac.compare_digest(expected, given)


# --------------------------------------------------------------------------
# Event processing — the only place a role is upgraded
# --------------------------------------------------------------------------
EVENT_TYPES = {"checkout.completed": "paid", "checkout.failed": "failed"}


def process_event(db: Session, event: dict) -> str:
    """Apply a verified provider event. Idempotent on event id. Returns an outcome tag."""
    event_id, etype = str(event.get("id", "")), event.get("type")
    session_id = str((event.get("data") or {}).get("session_id", ""))
    if not event_id or etype not in EVENT_TYPES or not session_id:
        return "ignored"
    if db.scalar(select(Payment.id).where(Payment.event_id == event_id)):
        return "duplicate"

    pay = db.get(Payment, session_id)
    if pay is None or pay.status != "pending":
        return "ignored"
    pay.status = EVENT_TYPES[etype]
    pay.event_id = event_id
    if pay.status == "paid":
        user = db.get(User, pay.user_id)
        if user is not None and user.role == Role.free:  # never touch admins
            user.role = Role(pay.plan)
        db.add(UsageEvent(user_id=pay.user_id, feature="upgrade", cost=0))
    try:
        db.commit()
    except IntegrityError:  # same event delivered concurrently
        db.rollback()
        return "duplicate"
    log.info("payment %s -> %s (event %s)", pay.id, pay.status, event_id)
    return pay.status


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
router = APIRouter(prefix="/api/billing", tags=["billing"])


class CheckoutIn(BaseModel):
    plan: Literal["paid"] = "paid"


class MockCompleteIn(BaseModel):
    session_id: str
    outcome: Literal["success", "failure"] = "success"


def _session_out(p: Payment) -> dict:
    return {"session_id": p.id, "plan": p.plan, "plan_name": plans.plan_for(Role(p.plan)).name,
            "amount": p.amount, "currency": p.currency, "status": p.status,
            "provider": p.provider, "checkout_url": f"/checkout.html?session={p.id}"}


def _owned_session(db: Session, session_id: str, user: User) -> Payment:
    pay = db.get(Payment, session_id[:40])
    if pay is None or pay.user_id != user.id:
        raise _fail(404, "not_found", "Checkout session not found.")
    return pay


@router.post("/checkout", status_code=201)
def create_checkout(body: CheckoutIn, user: User = Depends(auth.current_user), db: Session = Depends(get_db)):
    if user.role != Role.free:
        raise _fail(409, "already_subscribed", "Your account already has Pro features.")
    target = Role(body.plan)
    pay = Payment(id="cs_" + secrets.token_hex(16), user_id=user.id, plan=target.value,
                  amount=plans.PRICES[target], currency=plans.CURRENCY, provider="mock")
    # Real provider: create their checkout session here and store its id / hosted URL.
    db.add(pay)
    db.commit()
    return _session_out(pay)


@router.get("/checkout/{session_id}")
def get_checkout(session_id: str, user: User = Depends(auth.current_user), db: Session = Depends(get_db)):
    return _session_out(_owned_session(db, session_id, user))


@router.post("/mock/complete")
def mock_complete(body: MockCompleteIn, user: User = Depends(auth.current_user),
                  db: Session = Depends(get_db)):
    """Stand-in for the provider's hosted page: emits a signed event and delivers it
    through the same verification path the real webhook uses."""
    if not MOCK_PAYMENTS:
        raise _fail(404, "not_found", "Not found.")
    pay = _owned_session(db, body.session_id, user)
    if pay.status != "pending":
        raise _fail(409, "session_closed", "This checkout session is already closed.")
    event = {"id": "evt_" + secrets.token_hex(12),
             "type": "checkout.completed" if body.outcome == "success" else "checkout.failed",
             "data": {"session_id": pay.id}}
    raw = json.dumps(event).encode()
    if not verify(raw, sign(raw)):  # exercise the real check, not a shortcut
        raise _fail(500, "signature_error", "Could not sign the payment event.")
    outcome = process_event(db, event)
    db.refresh(pay)
    return {"outcome": outcome, **_session_out(pay)}


@router.post("/webhook")
async def webhook(request: Request, db: Session = Depends(get_db)):
    """Provider -> us. Authenticated by HMAC signature, not by a session cookie."""
    raw = await request.body()
    if len(raw) > 64_000 or not verify(raw, request.headers.get(SIGNATURE_HEADER)):
        raise _fail(400, "bad_signature", "Invalid webhook signature.")
    try:
        event = json.loads(raw)
    except ValueError:
        raise _fail(400, "bad_payload", "Invalid JSON.") from None
    if not isinstance(event, dict):
        raise _fail(400, "bad_payload", "Invalid event.")
    return {"received": True, "outcome": process_event(db, event)}


@router.post("/cancel")
def cancel(user: User = Depends(auth.current_user), db: Session = Depends(get_db)):
    """Downgrade Pro -> Free (demo; a real provider would send subscription.deleted)."""
    if user.role != Role.paid:
        raise _fail(409, "not_subscribed", "You're not on the Pro plan.")
    user.role = Role.free
    db.add(UsageEvent(user_id=user.id, feature="downgrade", cost=0))
    db.commit()
    return {"ok": True, "role": user.role.value}
