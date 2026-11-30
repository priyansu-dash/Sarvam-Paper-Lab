"""Run Alembic migrations programmatically (used at app startup and by tests)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

_INI = Path(__file__).resolve().parent / "alembic.ini"


def upgrade_to_head() -> None:
    command.upgrade(Config(str(_INI)), "head")


if __name__ == "__main__":
    upgrade_to_head()
