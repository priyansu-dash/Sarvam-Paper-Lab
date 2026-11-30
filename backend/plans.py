"""
Tiers, feature access and credit costs — the single source of truth.

Credits refill daily at 00:00 UTC (lazily, on the next charge or usage read).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from models import Role


class Feature:
    UPLOAD = "upload"          # OCR a new paper
    SUMMARIZE = "summarize"
    ASK = "ask"                # grounded Q&A over the paper (retrieval + LLM)
    TTS = "tts"                # text-to-speech (summary or answer)
    TRANSCRIBE = "transcribe"  # speech-to-text


COSTS: dict[str, int] = {
    Feature.UPLOAD: 3,
    Feature.SUMMARIZE: 2,
    Feature.ASK: 1,
    Feature.TTS: 1,
    Feature.TRANSCRIBE: 1,
}

_BASIC = frozenset({Feature.UPLOAD, Feature.SUMMARIZE, Feature.ASK})
_ALL = frozenset(COSTS)


@dataclass(frozen=True)
class Plan:
    name: str
    daily_credits: int | None   # None = unlimited
    features: frozenset[str]
    max_pages: int | None       # per uploaded paper; None = no tier cap
    max_chats: int


MAX_CHATS = 5

PLANS: dict[Role, Plan] = {
    Role.free: Plan("Free", 15, _BASIC, 30, MAX_CHATS),
    Role.paid: Plan("Pro", 40, _ALL, None, MAX_CHATS),
    Role.admin: Plan("Admin", None, _ALL, None, MAX_CHATS),
}


def plan_for(role: Role) -> Plan:
    return PLANS[role]


def day_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def next_reset(now: datetime | None = None) -> datetime:
    return day_start(now) + timedelta(days=1)


# Price per month in minor units (paise). Only purchasable tiers are listed.
PRICES: dict[Role, int] = {Role.paid: 19_900}
CURRENCY = "INR"


def public_catalog() -> list[dict]:
    """Tier table for the pricing page / UI."""
    return [
        {"role": role.value, "name": p.name, "daily_credits": p.daily_credits,
         "features": sorted(p.features), "max_pages": p.max_pages, "max_chats": p.max_chats,
         "price": PRICES.get(role, 0), "currency": CURRENCY}
        for role, p in PLANS.items()
    ]
