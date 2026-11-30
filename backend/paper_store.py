"""
Paper (chat) repository, backed by the database.

A "chat" is one uploaded paper: its OCR text, summary and Q&A messages. Every
lookup is scoped to an owner, so one user can never read another user's paper.
Functions are synchronous; async routes call them via asyncio.to_thread.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import defer

from db import SessionLocal
from models import Message, Paper, User, utcnow


class ChatLimitReached(Exception):
    pass


def create(owner_id: int, filename: str, page_count: int, chunk_count: int, max_chats: int) -> Paper:
    with SessionLocal() as db:
        # Lock the owner's row so two concurrent uploads can't both pass the limit check
        # (FOR UPDATE on Postgres; SQLite serialises writers anyway).
        db.execute(select(User.id).where(User.id == owner_id).with_for_update())
        count = db.scalar(select(func.count()).select_from(Paper).where(Paper.owner_id == owner_id))
        if count >= max_chats:
            db.rollback()
            raise ChatLimitReached
        paper = Paper(
            id=uuid.uuid4().hex[:12], owner_id=owner_id, filename=filename[:255],
            page_count=page_count, chunk_count=chunk_count, stage="Waiting for OCR slot",
            warnings=[], keyterms=[],
        )
        db.add(paper)
        db.commit()
        return paper


def get(paper_id: str, owner_id: int) -> Paper | None:
    with SessionLocal() as db:
        return db.scalar(select(Paper).where(Paper.id == paper_id, Paper.owner_id == owner_id))


def update_fields(paper_id: str, **fields: Any) -> None:
    fields["updated_at"] = utcnow()
    with SessionLocal() as db:
        db.execute(update(Paper).where(Paper.id == paper_id).values(**fields))
        db.commit()


def delete_paper(paper_id: str, owner_id: int) -> bool:
    with SessionLocal() as db:
        db.execute(delete(Message).where(
            Message.paper_id.in_(select(Paper.id).where(Paper.id == paper_id, Paper.owner_id == owner_id))))
        n = db.execute(delete(Paper).where(Paper.id == paper_id, Paper.owner_id == owner_id)).rowcount
        db.commit()
        return n > 0


def list_for(owner_id: int) -> list[dict[str, Any]]:
    """Chat list without the (large) paper text."""
    with SessionLocal() as db:
        papers = db.scalars(
            select(Paper).options(defer(Paper.text), defer(Paper.summary))
            .where(Paper.owner_id == owner_id).order_by(Paper.updated_at.desc())
        ).all()
        counts = dict(db.execute(
            select(Message.paper_id, func.count()).where(Message.paper_id.in_([p.id for p in papers]))
            .group_by(Message.paper_id)
        ).all()) if papers else {}
        return [{
            "paper_id": p.id, "filename": p.filename, "state": p.state, "page_count": p.page_count,
            "message_count": counts.get(p.id, 0),
            "created_at": p.created_at.isoformat(), "updated_at": p.updated_at.isoformat(),
        } for p in papers]


def history(paper_id: str, limit: int | None = None) -> list[dict[str, str]]:
    with SessionLocal() as db:
        q = select(Message).where(Message.paper_id == paper_id).order_by(Message.id.desc())
        if limit:
            q = q.limit(limit)
        rows = list(reversed(db.scalars(q).all()))
        return [{"role": m.role, "content": m.content} for m in rows]


def add_turn(paper_id: str, question: str, answer: str) -> None:
    with SessionLocal() as db:
        db.add_all([Message(paper_id=paper_id, role="user", content=question),
                    Message(paper_id=paper_id, role="assistant", content=answer)])
        db.execute(update(Paper).where(Paper.id == paper_id).values(updated_at=utcnow()))
        db.commit()


def clear_history(paper_id: str) -> None:
    with SessionLocal() as db:
        db.execute(delete(Message).where(Message.paper_id == paper_id))
        db.commit()


def fail_interrupted() -> int:
    """On startup: papers left mid-OCR by a restart can never finish; mark them failed."""
    with SessionLocal() as db:
        n = db.execute(
            update(Paper).where(Paper.state.in_(["queued", "processing"]))
            .values(state="failed", stage="Failed",
                    error={"code": "interrupted",
                           "message": "The server restarted during OCR. Delete this chat and upload again."})
        ).rowcount
        db.commit()
        return n


def public(paper: Paper, include_preview: bool = True) -> dict[str, Any]:
    out = {
        "paper_id": paper.id,
        "filename": paper.filename,
        "state": paper.state,
        "stage": paper.stage,
        "page_count": paper.page_count,
        "chunk_count": paper.chunk_count,
        "chunks_done": paper.chunks_done,
        "char_count": len(paper.text or ""),
        "warnings": paper.warnings or [],
        "error": paper.error,
        "has_summary": paper.summary is not None,
    }
    if include_preview and paper.state == "ready":
        out["preview"] = (paper.text or "")[:1200]
    return out
