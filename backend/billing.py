"""
Credit accounting.

charge() is race-safe: the daily reset and the limit check-and-increment are each a
single conditional UPDATE, so two concurrent requests can't both spend the last credit.
If the paid-for work then fails, refund() gives the credits back. Every charge and
refund is written to usage_events (refunds as negative cost).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

import plans
from db import SessionLocal
from models import UsageEvent, User


def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def require_feature(user: User, feature: str) -> plans.Plan:
    plan = plans.plan_for(user.role)
    if feature not in plan.features:
        raise _fail(403, "feature_locked",
                    f"{feature.upper()} is available on the Pro plan. Upgrade to unlock it.")
    return plan


def _apply_daily_reset(db: Session, user_id: int) -> None:
    start = plans.day_start()
    db.execute(
        update(User)
        .where(User.id == user_id, User.credits_reset_at < start)
        .values(credits_used=0, credits_reset_at=datetime.now(timezone.utc))
    )


def charge(user: User, feature: str) -> int:
    """Check access and spend credits for `feature`. Returns the cost charged."""
    plan = require_feature(user, feature)
    cost = plans.COSTS[feature]
    with SessionLocal() as db:
        _apply_daily_reset(db, user.id)
        stmt = update(User).where(User.id == user.id).values(credits_used=User.credits_used + cost)
        if plan.daily_credits is not None:
            stmt = stmt.where(User.credits_used + cost <= plan.daily_credits)
        if db.execute(stmt).rowcount == 0:
            db.rollback()
            raise _fail(402, "credits_exhausted",
                        f"Not enough credits for this ({cost} needed). Credits refill daily at 00:00 UTC.")
        db.add(UsageEvent(user_id=user.id, feature=feature, cost=cost))
        db.commit()
    return cost


def refund(user_id: int, feature: str, cost: int) -> None:
    if cost <= 0:
        return
    with SessionLocal() as db:
        db.execute(
            update(User).where(User.id == user_id)
            .values(credits_used=User.credits_used - cost)
            .where(User.credits_used >= cost)
        )
        db.add(UsageEvent(user_id=user_id, feature=feature, cost=-cost))
        db.commit()


def usage(user: User) -> dict:
    plan = plans.plan_for(user.role)
    with SessionLocal() as db:
        _apply_daily_reset(db, user.id)
        db.commit()
        used = db.scalar(select(User.credits_used).where(User.id == user.id)) or 0
        recent = db.scalars(
            select(UsageEvent).where(UsageEvent.user_id == user.id)
            .order_by(UsageEvent.id.desc()).limit(10)
        ).all()
    limit = plan.daily_credits
    return {
        "plan": {"role": user.role.value, "name": plan.name, "features": sorted(plan.features),
                 "max_pages": plan.max_pages, "max_chats": plan.max_chats},
        "credits": {"limit": limit, "used": used,
                    "remaining": None if limit is None else max(0, limit - used),
                    "resets_at": plans.next_reset().isoformat()},
        "costs": plans.COSTS,
        "recent": [{"feature": e.feature, "cost": e.cost, "at": e.created_at.isoformat()} for e in recent],
    }
