"""
Authentication: username + password accounts, JWT in an httpOnly cookie.

- Passwords hashed with Argon2id (argon2-cffi); never stored or logged in plain text.
- Session = short-lived HS256 JWT in an httpOnly, SameSite=Strict cookie, so page
  JavaScript can't read it (XSS can't steal it) and cross-site requests don't carry it.
- The user row is re-loaded on every request, so role changes / deletions apply at once.
- Login and register are rate-limited per client IP; login errors are generic so
  they don't reveal whether a username exists.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db import get_db
from models import Role, User

COOKIE_NAME = "session"
JWT_ALG = "HS256"
SESSION_HOURS = int(os.getenv("SESSION_HOURS", "12"))
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() != "false"

USERNAME_RE = re.compile(r"^[a-z0-9_]{3,32}$")
PASSWORD_MIN, PASSWORD_MAX = 10, 128

_ph = PasswordHasher()
# Verified against when the username doesn't exist, so timing doesn't reveal it.
_DUMMY_HASH = _ph.hash("not-a-real-password-placeholder")


def jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET", "").strip()
    if len(secret) < 32:
        raise RuntimeError(
            "JWT_SECRET must be set to at least 32 characters. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )
    return secret


# --------------------------------------------------------------------------
# Errors (same shape as main.fail)
# --------------------------------------------------------------------------
def _fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _ph.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def validate_username(raw: str) -> str:
    name = raw.strip().lower()
    if not USERNAME_RE.fullmatch(name):
        raise ValueError("Username must be 3-32 characters: letters, digits or underscore.")
    return name


def validate_password(pw: str) -> str:
    if not (PASSWORD_MIN <= len(pw) <= PASSWORD_MAX):
        raise ValueError(f"Password must be {PASSWORD_MIN}-{PASSWORD_MAX} characters.")
    return pw


# --------------------------------------------------------------------------
# Tokens / cookies
# --------------------------------------------------------------------------
def create_token(user_id: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": str(user_id), "iat": now, "exp": now + timedelta(hours=SESSION_HOURS)}
    return jwt.encode(payload, jwt_secret(), algorithm=JWT_ALG)


def decode_token(token: str) -> int | None:
    try:
        payload = jwt.decode(token, jwt_secret(), algorithms=[JWT_ALG], options={"require": ["sub", "exp"]})
        return int(payload["sub"])
    except (jwt.PyJWTError, ValueError, KeyError):
        return None


def set_session_cookie(resp: Response, user_id: int) -> None:
    resp.set_cookie(
        COOKIE_NAME, create_token(user_id),
        max_age=SESSION_HOURS * 3600, httponly=True, secure=COOKIE_SECURE, samesite="strict", path="/",
    )


def clear_session_cookie(resp: Response) -> None:
    resp.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=COOKIE_SECURE, samesite="strict")


# --------------------------------------------------------------------------
# Dependencies
# --------------------------------------------------------------------------
def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = request.cookies.get(COOKIE_NAME)
    user_id = decode_token(token) if token else None
    user = db.get(User, user_id) if user_id is not None else None
    if user is None:
        raise _fail(401, "not_authenticated", "Please log in.")
    return user


def require_role(*roles: Role):
    def dep(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise _fail(403, "forbidden", "You don't have access to this.")
        return user
    return dep


# --------------------------------------------------------------------------
# Rate limiting (in-memory sliding window; per process — fine for a single
# instance. Swap for Redis if running several workers.)
# --------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, limit: int, window_s: float):
        self.limit, self.window = limit, window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                retry = int(self.window - (now - q[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail={"code": "rate_limited", "message": f"Too many attempts. Try again in {retry}s."},
                    headers={"Retry-After": str(retry)},
                )
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = RateLimiter(limit=5, window_s=60)
register_limiter = RateLimiter(limit=5, window_s=3600)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --------------------------------------------------------------------------
# CSRF defence in depth: reject state-changing requests from other origins.
# (SameSite=Strict already stops the cookie being sent cross-site.)
# --------------------------------------------------------------------------
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def origin_allowed(request: Request) -> bool:
    if request.method in SAFE_METHODS:
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return True  # non-browser clients (curl, tests) send no Origin
    host = request.headers.get("host", "")
    return origin in {f"http://{host}", f"https://{host}"}


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
router = APIRouter(prefix="/api/auth", tags=["auth"])


class Credentials(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=PASSWORD_MAX * 4)


class RegisterIn(Credentials):
    @field_validator("username")
    @classmethod
    def _u(cls, v: str) -> str:
        return validate_username(v)

    @field_validator("password")
    @classmethod
    def _p(cls, v: str) -> str:
        return validate_password(v)


@router.post("/register", status_code=201)
def register(body: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    register_limiter.check(_client_ip(request))
    user = User(username=body.username, password_hash=hash_password(body.password), role=Role.free)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _fail(409, "username_taken", "That username is already taken.")
    set_session_cookie(response, user.id)
    return {"user": user.public()}


@router.post("/login")
def login(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    login_limiter.check(_client_ip(request))
    name = body.username.strip().lower()
    user = db.scalar(select(User).where(User.username == name)) if USERNAME_RE.fullmatch(name) else None
    ok = verify_password(user.password_hash if user else _DUMMY_HASH, body.password)
    if not (user and ok):
        raise _fail(401, "invalid_credentials", "Invalid username or password.")
    if _ph.check_needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
        db.commit()
    set_session_cookie(response, user.id)
    return {"user": user.public()}


@router.post("/logout")
def logout(response: Response):
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return {"user": user.public()}
