"""Alembic environment: uses the app's engine/URL and model metadata."""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pgvector.sqlalchemy  # noqa: F401  (teaches reflection the "vector" type for alembic check)

import models  # noqa: F401  (registers tables on Base.metadata)
from db import Base, make_engine, migration_url

target_metadata = Base.metadata


def run_offline() -> None:
    context.configure(url=migration_url(), target_metadata=target_metadata, literal_binds=True,
                      render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    connectable = context.config.attributes.get("connection")
    if connectable is not None:
        _run(connectable)
        return
    engine = make_engine(migration_url())
    with engine.connect() as conn:
        _run(conn)
    engine.dispose()


def _run(conn) -> None:
    # render_as_batch: lets ALTER TABLE migrations work on SQLite too.
    context.configure(connection=conn, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
