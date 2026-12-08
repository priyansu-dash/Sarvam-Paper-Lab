"""RAG: chunk storage, chunking, retrieval, and the cited Q&A path."""

from __future__ import annotations

from sqlalchemy import func, select

import paper_store
from db import SessionLocal
from models import PaperChunk, User


def make_paper(text: str = "", username: str = "ragger") -> str:
    with SessionLocal() as db:
        u = User(username=username, password_hash="x")
        db.add(u)
        db.commit()
        uid = u.id
    p = paper_store.create(uid, "p.pdf", 1, 1, max_chats=5)
    paper_store.update_fields(p.id, text=text, state="ready")
    return p.id, uid


def chunk_count(pid: str) -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(PaperChunk).where(PaperChunk.paper_id == pid))


def test_chunk_roundtrip_and_cascade():
    pid, uid = make_paper()
    with SessionLocal() as db:
        db.add(PaperChunk(paper_id=pid, ord=0, heading=None, text="t", embedding=[0.1] * 384))
        db.commit()
    with SessionLocal() as db:
        ch = db.scalar(select(PaperChunk).where(PaperChunk.paper_id == pid))
        assert len(ch.embedding) == 384
        assert abs(ch.embedding[0] - 0.1) < 1e-6
    assert paper_store.delete_paper(pid, uid)
    assert chunk_count(pid) == 0


# ----------------------------------------------------------------- chunking
import rag  # noqa: E402

FILLER = "This sentence is generic filler about the experimental setup and results. "


def long_md() -> str:
    return ("# Intro\n\n" + (FILLER * 8 + "\n\n") * 2
            + "## Method\n\n" + (FILLER * 8 + "\n\n") * 2
            + "We apply dropout regularization to every attention layer.\n\n"
            + "## Results\n\n" + (FILLER * 8 + "\n\n") * 2)


def test_chunker_sizes_and_headings():
    chunks = rag.chunk_markdown(long_md())
    assert len(chunks) > 2
    assert [c.ord for c in chunks] == list(range(len(chunks)))
    assert all(len(c.text) <= 1400 for c in chunks)
    for a, b in zip(chunks, chunks[1:], strict=False):
        assert a.text[-100:] in b.text
    assert any(c.heading == "Method" and "dropout" in c.text for c in chunks)


def test_chunker_no_headings():
    chunks = rag.chunk_markdown((FILLER * 10 + "\n\n") * 4)
    assert chunks and all(c.heading is None for c in chunks)


def test_chunker_tiny():
    chunks = rag.chunk_markdown("short")
    assert len(chunks) == 1 and chunks[0].text == "short"


def test_rrf():
    fused = rag.rrf([[1, 2, 3], [3, 1]])
    assert fused[0] == 1
    assert set(fused) == {1, 2, 3}


def test_retrieve_finds_relevant_and_includes_first():
    pid, _ = make_paper(long_md())
    assert rag.index_paper(pid, long_md()) > 2
    got = rag.retrieve(pid, "dropout regularization")
    ords = [c.ord for c in got]
    assert 0 in ords
    assert any("dropout regularization" in c.text for c in got)
    assert len(got) <= 7
    assert ords == sorted(ords) and len(set(ords)) == len(ords)


def test_retrieve_tiny_paper():
    pid, _ = make_paper("tiny paper")
    rag.index_paper(pid, "tiny paper")
    assert len(rag.retrieve(pid, "anything")) == 1


def test_index_paper_replaces_and_marks_indexed():
    pid, uid = make_paper(long_md())
    n = rag.index_paper(pid, long_md())
    assert rag.index_paper(pid, long_md()) == n
    assert chunk_count(pid) == n
    assert paper_store.get(pid, uid).indexed


# ----------------------------------------------------------------- API wiring
import main  # noqa: E402
import sarvam_client as sarvam  # noqa: E402
from models import Paper  # noqa: E402
from tests.test_chats_and_credits import fake_sarvam, signup, upload_ready  # noqa: E402, F401


def _get_paper(pid: str) -> Paper:
    with SessionLocal() as db:
        return db.get(Paper, pid)


def test_upload_indexes_paper(client):
    signup(client)
    pid = upload_ready(client)
    assert _get_paper(pid).indexed
    assert chunk_count(pid) > 0


def test_ask_returns_sources_and_numbered_prompt(client, monkeypatch):
    seen = {}

    async def chat(messages, **kw):
        seen["prompt"] = "\n".join(m["content"] for m in messages)
        return {"content": "It uses attention.", "finish_reason": "stop"}

    monkeypatch.setattr(sarvam, "chat", chat)
    signup(client)
    pid = upload_ready(client)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "what is attention"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "[1]" in seen["prompt"]
    assert body["sources"]
    for s in body["sources"]:
        assert set(s) == {"n", "heading", "snippet"}
        assert len(s["snippet"]) <= 300


def test_ask_strips_source_marker(client, monkeypatch):
    async def chat(messages, **kw):
        return {"content": "It uses attention. (sources 1, 2)", "finish_reason": "stop"}

    monkeypatch.setattr(sarvam, "chat", chat)
    signup(client)
    pid = upload_ready(client)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "what is attention"})
    assert r.json()["answer"] == "It uses attention."


def test_index_failure_falls_back(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(rag, "index_paper", boom)
    signup(client)
    pid = upload_ready(client)
    p = _get_paper(pid)
    assert p.state == "ready" and not p.indexed
    assert any("index" in w.lower() for w in p.warnings)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "what is attention"})
    assert r.status_code == 200
    assert r.json()["sources"] == [] and r.json()["answer"]


def test_lazy_index_old_paper(client):
    signup(client)
    pid = upload_ready(client)
    paper_store.update_fields(pid, indexed=False)
    with SessionLocal() as db:
        db.query(PaperChunk).filter(PaperChunk.paper_id == pid).delete()
        db.commit()
    r = client.post("/api/ask", json={"paper_id": pid, "question": "what is attention"})
    assert r.status_code == 200 and r.json()["sources"]
    assert _get_paper(pid).indexed


def test_prompt_allows_related_background_knowledge():
    p = main.QA_SYSTEM.lower()
    assert "general knowledge" in p
    assert "goes beyond the paper" in p
    assert "never present general knowledge as a claim made by the paper" in p
    assert "answer strictly from" not in p


def test_general_knowledge_answer_without_marker_is_kept(client, monkeypatch):
    reply = "The paper doesn't derive this, but in general the Navier-Stokes equations describe momentum."

    async def chat(messages, **kw):
        return {"content": reply, "finish_reason": "stop"}

    monkeypatch.setattr(sarvam, "chat", chat)
    signup(client)
    pid = upload_ready(client)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "what is the navier stokes equation"})
    assert r.json()["answer"] == reply


def test_ask_retries_without_reasoning_when_tokens_run_out(client, monkeypatch):
    calls = []

    async def chat(messages, **kw):
        calls.append(kw)
        if len(calls) == 1:
            return {"content": "", "finish_reason": "length"}
        return {"content": "Add more experiments.", "finish_reason": "stop"}

    monkeypatch.setattr(sarvam, "chat", chat)
    signup(client)
    pid = upload_ready(client)
    r = client.post("/api/ask", json={"paper_id": pid, "question": "how can this paper be improved"})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == "Add more experiments."
    assert calls[0]["max_tokens"] == 6000 and calls[0]["reasoning_effort"] == "low"
    assert len(calls) == 2 and calls[1]["reasoning_effort"] is None


def test_ask_does_not_retry_on_normal_answer(client, monkeypatch):
    calls = []

    async def chat(messages, **kw):
        calls.append(kw)
        return {"content": "Fine.", "finish_reason": "stop"}

    monkeypatch.setattr(sarvam, "chat", chat)
    signup(client)
    pid = upload_ready(client)
    client.post("/api/ask", json={"paper_id": pid, "question": "what is attention"})
    assert len(calls) == 1
