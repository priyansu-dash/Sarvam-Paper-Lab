"""
Admin API (role=admin only). Admins can view users/usage/payments, switch users
between free and paid, and reset credits. Admin accounts themselves can't be
created, changed or demoted here — only via create_admin.py.
"""

from __future__ import annotations

import logging
from datetime import timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import auth
import plans
from db import get_db
from models import Paper, Payment, Role, UsageEvent, User, utcnow

log = logging.getLogger("admin")

router = APIRouter(prefix="/api/admin", tags=["admin"])
AdminUser = Depends(auth.require_role(Role.admin))


def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _user_out(u: User, chats: int) -> dict:
    plan = plans.plan_for(u.role)
    reset_at = u.credits_reset_at
    if reset_at.tzinfo is None:  # SQLite drops tzinfo
        reset_at = reset_at.replace(tzinfo=timezone.utc)
    used = 0 if reset_at < plans.day_start() else u.credits_used  # lazy daily reset
    return {"id": u.id, "username": u.username, "role": u.role.value, "plan": plan.name,
            "credits_used": used, "credits_limit": plan.daily_credits, "chats": chats,
            "created_at": u.created_at.isoformat()}


def _target(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if u is None:
        raise _fail(404, "not_found", "User not found.")
    if u.role == Role.admin:
        raise _fail(403, "admin_protected", "Admin accounts can't be modified here.")
    return u


def _chat_count(db: Session, user_id: int) -> int:
    return db.scalar(select(func.count()).select_from(Paper).where(Paper.owner_id == user_id)) or 0


@router.get("/stats")
def stats(_: User = AdminUser, db: Session = Depends(get_db)):
    by_role = dict(db.execute(select(User.role, func.count()).group_by(User.role)).all())
    today = plans.day_start()
    return {
        "users": {r.value: by_role.get(r, 0) for r in Role},
        "credits_spent_today": db.scalar(
            select(func.coalesce(func.sum(UsageEvent.cost), 0)).where(UsageEvent.created_at >= today)),
        "payments": {"paid": db.scalar(select(func.count()).where(Payment.status == "paid")) or 0,
                     "revenue": db.scalar(select(func.coalesce(func.sum(Payment.amount), 0))
                                          .where(Payment.status == "paid")),
                     "currency": plans.CURRENCY},
    }


@router.get("/users")
def list_users(_: User = AdminUser, db: Session = Depends(get_db),
               q: str = Query("", max_length=32), limit: int = Query(100, ge=1, le=500)):
    chats = (select(Paper.owner_id, func.count().label("n")).group_by(Paper.owner_id).subquery())
    stmt = (select(User, func.coalesce(chats.c.n, 0))
            .outerjoin(chats, chats.c.owner_id == User.id).order_by(User.id).limit(limit))
    if q:
        stmt = stmt.where(User.username.contains(q.strip()))  # bound parameter, not string SQL
    return {"users": [_user_out(u, n) for u, n in db.execute(stmt).all()]}


class RoleIn(BaseModel):
    role: Literal["free", "paid"]


@router.patch("/users/{user_id}")
def set_role(user_id: int, body: RoleIn, admin: User = AdminUser, db: Session = Depends(get_db)):
    u = _target(db, user_id)
    u.role = Role(body.role)
    db.add(UsageEvent(user_id=u.id, feature=f"admin_set_{body.role}", cost=0))
    db.commit()
    log.info("admin %s set user %s role=%s", admin.id, u.id, body.role)
    return _user_out(u, _chat_count(db, u.id))


@router.post("/users/{user_id}/reset-credits")
def reset_credits(user_id: int, admin: User = AdminUser, db: Session = Depends(get_db)):
    u = _target(db, user_id)
    u.credits_used = 0
    u.credits_reset_at = utcnow()
    db.add(UsageEvent(user_id=u.id, feature="admin_reset", cost=0))
    db.commit()
    log.info("admin %s reset credits of user %s", admin.id, u.id)
    return _user_out(u, _chat_count(db, u.id))


@router.get("/usage")
def usage(_: User = AdminUser, db: Session = Depends(get_db),
          user_id: int | None = None, limit: int = Query(50, ge=1, le=500)):
    stmt = (select(UsageEvent, User.username).join(User, User.id == UsageEvent.user_id)
            .order_by(UsageEvent.id.desc()).limit(limit))
    if user_id is not None:
        stmt = stmt.where(UsageEvent.user_id == user_id)
    return {"events": [{"id": e.id, "user_id": e.user_id, "username": name, "feature": e.feature,
                        "cost": e.cost, "at": e.created_at.isoformat()}
                       for e, name in db.execute(stmt).all()]}


@router.get("/payments")
def payments(_: User = AdminUser, db: Session = Depends(get_db), limit: int = Query(50, ge=1, le=500)):
    stmt = (select(Payment, User.username).join(User, User.id == Payment.user_id)
            .order_by(Payment.created_at.desc()).limit(limit))
    return {"payments": [{"id": p.id, "username": name, "plan": p.plan, "amount": p.amount,
                          "currency": p.currency, "status": p.status, "provider": p.provider,
                          "at": p.created_at.isoformat()} for p, name in db.execute(stmt).all()]}
