"""
Database setup (SQLAlchemy 2.x).

DATABASE_URL selects the backend:
  - unset / sqlite:///...      -> SQLite file (local dev, tests)
  - postgresql://...           -> Postgres (Neon in deployment, Docker Compose locally)

For Neon: DATABASE_URL = the *pooled* connection string (host contains "-pooler"),
DATABASE_URL_DIRECT = the direct one, used for migrations (DDL shouldn't go through
PgBouncer). Plain postgres:// / postgresql:// URLs are mapped to the psycopg 3 driver.

All queries go through the ORM / bound parameters — never string-built SQL.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

# Load .env before anything reads config (db is imported first by auth/main/alembic).
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

_DEFAULT_SQLITE = Path(__file__).resolve().parent.parent / "data" / "app.db"


def _normalize(url: str) -> str:
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return _normalize(url)
    _DEFAULT_SQLITE.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{_DEFAULT_SQLITE}"


def migration_url() -> str:
    """Direct (non-pooled) URL for Alembic; falls back to DATABASE_URL."""
    direct = os.getenv("DATABASE_URL_DIRECT", "").strip()
    return _normalize(direct) if direct else database_url()


def make_engine(url: str | None = None) -> Engine:
    url = url or database_url()
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        # FastAPI runs sync deps in a threadpool; allow cross-thread use.
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        # Neon scales to zero and drops idle connections: recycle them, keep the pool small
        # (free tier), and disable server-side prepared statements for the PgBouncer pooler.
        kwargs.update(pool_size=5, max_overflow=5, pool_recycle=300,
                      connect_args={"prepare_threshold": None})
    eng = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _fk_on(dbapi_conn, _):  # enforce foreign keys in SQLite
            dbapi_conn.execute("PRAGMA foreign_keys=ON")
    return eng


class Base(DeclarativeBase):
    pass


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
