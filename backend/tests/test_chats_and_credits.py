"""Phase 2: chat ownership, 5-chat limit, tiers, credits, refunds, daily reset."""

from __future__ import annotations

import base64
import io
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from pypdf import PdfWriter
from sqlalchemy import select, update

import billing
import main
import paper_store
import plans
import sarvam_client as sarvam
from db import SessionLocal
from models import Role, UsageEvent, User

PW = "correct horse battery"


# ----------------------------------------------------------------- fakes
@pytest.fixture(autouse=True)
def fake_sarvam(monkeypatch):
    calls = {"chat": 0}

    async def digitise_create(pdf_bytes, filename, language="en-IN"):
        return "job-1"

    async def digitise_wait(job_id, **kw):
        return {"status": "completed"}

    async def digitise_results_markdown(job_id):
        return ("# A Paper\n\nTransformers use attention. " * 20, "md")

    async def chat(messages, **kw):
        calls["chat"] += 1
        return {"content": "It uses attention.", "finish_reason": "stop"}

    async def tts_rest(text, **kw):
        return base64.b64encode(b"ID3fake-mp3").decode()

    async def transcribe(audio, filename, content_type, **kw):
        return {"transcript": "what is attention", "language_code": "en-IN"}

    for name, fn in dict(digitise_create=digitise_create, digitise_wait=digitise_wait,
                         digitise_results_markdown=digitise_results_markdown, chat=chat,
                         tts_rest=tts_rest, transcribe=transcribe).items():
        monkeypatch.setattr(sarvam, name, fn)
    monkeypatch.setattr(main, "OCR_MIN_GAP_SECONDS", 0)
    return calls


def pdf_bytes(pages: int = 2) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


# ----------------------------------------------------------------- helpers
def signup(client, username="alice", role: Role = Role.free):
    client.cookies.clear()
    r = client.post("/api/auth/register", json={"username": username, "password": PW})
    assert r.status_code == 201, r.text
    uid = r.json()["user"]["id"]
    if role != Role.free:
        set_user(uid, role=role)
    return uid


def set_user(uid, **values):
    with SessionLocal() as db:
        db.execute(update(User).where(User.id == uid).values(**values))
        db.commit()


def credits_used(uid) -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.credits_used).where(User.id == uid))


def upload(client, pages=2):
    return client.post("/api/upload", files={"file": ("p.pdf", pdf_bytes(pages), "application/pdf")})


def upload_ready(client, pages=2) -> str:
    r = upload(client, pages)
    assert r.status_code == 202, r.text
    pid = r.json()["paper_id"]
    for _ in range(100):
        st = client.get(f"/api/papers/{pid}").json()
        if st["state"] in ("ready", "failed"):
            break
        time.sleep(0.02)
    assert st["state"] == "ready", st
    return pid


# ----------------------------------------------------------------- tests
def test_upload_ocr_persists_and_charges(client):
    uid = signup(client)
    pid = upload_ready(client)
    assert credits_used(uid) == plans.COSTS["upload"]
    chat = client.get(f"/api/chats/{pid}").json()
    assert chat["char_count"] > 0 and chat["messages"] == []


def test_ask_persists_history_and_reset_clears(client):
    signup(client)
    pid = upload_ready(client)
    for q in ("what is it?", "and why?"):
        assert client.post("/api/ask", json={"paper_id": pid, "question": q}).status_code == 200
    msgs = client.get(f"/api/chats/{pid}").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"] * 2
    client.post(f"/api/papers/{pid}/reset")
    assert client.get(f"/api/chats/{pid}").json()["messages"] == []


def test_summary_cached_is_free(client):
    uid = signup(client)
    pid = upload_ready(client)
    client.post("/api/summarize", json={"paper_id": pid})
    after_first = credits_used(uid)
    r = client.post("/api/summarize", json={"paper_id": pid})
    assert r.json()["cached"] is True and credits_used(uid) == after_first


@pytest.mark.parametrize("call", [
    lambda c: c.post("/api/tts", json={"text": "hello"}),
    lambda c: c.post("/api/tts/stream", json={"text": "hello"}),
    lambda c: c.post("/api/transcribe", files={"file": ("q.wav", b"RIFFxxxx", "audio/wav")}),
])
def test_free_tier_voice_features_locked(client, call):
    uid = signup(client)
    r = call(client)
    assert r.status_code == 403 and r.json()["error"]["code"] == "feature_locked"
    assert credits_used(uid) == 0


def test_paid_tier_can_use_voice(client):
    uid = signup(client, role=Role.paid)
    r = client.post("/api/tts", json={"text": "hello there"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    r = client.post("/api/transcribe", files={"file": ("q.wav", b"not-a-wav", "audio/wav")})
    assert r.status_code == 200
    assert credits_used(uid) == plans.COSTS["tts"] + plans.COSTS["transcribe"]


def test_credits_exhausted(client):
    uid = signup(client)
    pid = upload_ready(client)
    set_user(uid, credits_used=15)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "q"})
    assert r.status_code == 402 and r.json()["error"]["code"] == "credits_exhausted"


def test_failed_call_is_refunded(client, monkeypatch):
    uid = signup(client)
    pid = upload_ready(client)
    before = credits_used(uid)

    async def boom(*a, **k):
        raise sarvam.SarvamError(503, "upstream_down", "down")
    monkeypatch.setattr(sarvam, "chat", boom)
    assert client.post("/api/ask", json={"paper_id": pid, "question": "q"}).status_code >= 500
    assert credits_used(uid) == before
    with SessionLocal() as db:
        costs = [e.cost for e in db.scalars(select(UsageEvent).where(UsageEvent.user_id == uid))]
    assert costs[-2:] == [1, -1]


def test_failed_ocr_refunds_upload(client, monkeypatch):
    uid = signup(client)

    async def failed(job_id, **kw):
        return {"status": "failed"}
    monkeypatch.setattr(sarvam, "digitise_wait", failed)
    pid = upload(client).json()["paper_id"]
    for _ in range(100):
        if client.get(f"/api/papers/{pid}").json()["state"] == "failed":
            break
        time.sleep(0.02)
    time.sleep(0.05)
    assert credits_used(uid) == 0


def test_daily_refill(client):
    uid = signup(client)
    pid = upload_ready(client)
    set_user(uid, credits_used=15, credits_reset_at=datetime.now(timezone.utc) - timedelta(days=1))
    assert client.post("/api/ask", json={"paper_id": pid, "question": "q"}).status_code == 200
    assert credits_used(uid) == 1
    assert client.get("/api/me/usage").json()["credits"]["remaining"] == 14


def test_admin_unlimited(client):
    uid = signup(client, role=Role.admin)
    pid = upload_ready(client)
    set_user(uid, credits_used=10_000)
    assert client.post("/api/ask", json={"paper_id": pid, "question": "q"}).status_code == 200
    assert client.get("/api/me/usage").json()["credits"]["limit"] is None


def test_free_page_cap(client):
    uid = signup(client)
    r = upload(client, pages=31)
    assert r.status_code == 413 and r.json()["error"]["code"] == "page_limit"
    assert credits_used(uid) == 0
    signup(client, "pro_user", role=Role.paid)
    assert upload(client, pages=31).status_code == 202


def test_chat_limit_and_delete(client):
    uid = signup(client, role=Role.admin)
    for _ in range(plans.MAX_CHATS):
        upload_ready(client)
    r = upload(client)
    assert r.status_code == 409 and r.json()["error"]["code"] == "chat_limit_reached"
    chats = client.get("/api/chats").json()
    assert len(chats["chats"]) == plans.MAX_CHATS == chats["max_chats"]
    victim = chats["chats"][-1]["paper_id"]
    client.post("/api/ask", json={"paper_id": victim, "question": "q"})
    assert client.delete(f"/api/chats/{victim}").status_code == 200
    assert client.get(f"/api/chats/{victim}").status_code == 404
    assert upload(client).status_code == 202


def test_other_users_chats_are_invisible(client):
    signup(client, "alice")
    pid = upload_ready(client)
    signup(client, "mallory", role=Role.admin)  # even an admin can't read others' chats via these routes
    for r in (client.get(f"/api/papers/{pid}"), client.get(f"/api/chats/{pid}"),
              client.post("/api/ask", json={"paper_id": pid, "question": "q"}),
              client.post("/api/summarize", json={"paper_id": pid}),
              client.post(f"/api/papers/{pid}/reset"), client.delete(f"/api/chats/{pid}")):
        assert r.status_code == 404, r.text
    assert client.get("/api/chats").json()["chats"] == []


def test_tts_stream_token_bound_to_user(client):
    signup(client, "alice", role=Role.paid)
    url = client.post("/api/tts/stream", json={"text": "hello"}).json()["stream_url"]
    signup(client, "bob", role=Role.paid)
    assert client.get(url).status_code == 404


def test_concurrent_charges_cannot_overspend(client):
    uid = signup(client)
    set_user(uid, credits_used=14)  # exactly one credit left
    with SessionLocal() as db:
        user = db.get(User, uid)
    ok, errors = [], []

    def go():
        try:
            billing.charge(user, plans.Feature.ASK)
            ok.append(1)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 1 and credits_used(uid) == 15


def test_plans_catalogue_is_public(client):
    client.cookies.clear()
    body = client.get("/api/plans").json()
    assert {p["role"] for p in body["plans"]} == {"free", "paid", "admin"}
