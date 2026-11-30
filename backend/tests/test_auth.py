"""Auth: registration, login, sessions, route protection, abuse resistance."""

from __future__ import annotations

import pytest
from sqlalchemy import select

import auth
from db import SessionLocal
from models import Role, User

PW = "correct horse battery"


def register(client, username="alice", password=PW):
    return client.post("/api/auth/register", json={"username": username, "password": password})


def test_register_sets_httponly_cookie_and_hashes_password(client):
    r = register(client)
    assert r.status_code == 201
    assert r.json()["user"] == {"id": r.json()["user"]["id"], "username": "alice", "role": "free"}
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == "alice"))
        assert u.password_hash != PW and u.password_hash.startswith("$argon2id$")


def test_me_requires_session(client):
    assert client.get("/api/auth/me").status_code == 401
    register(client)
    assert client.get("/api/auth/me").json()["user"]["username"] == "alice"


def test_username_is_case_insensitive_and_unique(client):
    assert register(client, "Alice").status_code == 201
    client.cookies.clear()
    r = register(client, "ALICE")
    assert r.status_code == 409 and r.json()["error"]["code"] == "username_taken"


@pytest.mark.parametrize("bad", ["ab", "a" * 33, "bob smith", "bob'--", "x;DROP TABLE users", "<script>"])
def test_register_rejects_bad_usernames(client, bad):
    r = register(client, bad)
    assert r.status_code == 422


@pytest.mark.parametrize("bad", ["short", "x" * 129])
def test_register_rejects_bad_password_length(client, bad):
    assert register(client, password=bad).status_code == 422


def test_password_allows_any_characters(client):
    assert register(client, password="' OR 1=1; -- ünïcødé 🔐").status_code == 201


def test_login_logout_flow(client):
    register(client)
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"username": "alice", "password": PW})
    assert r.status_code == 200
    assert client.get("/api/auth/me").status_code == 200
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401


def test_login_errors_do_not_reveal_whether_user_exists(client):
    register(client)
    client.cookies.clear()
    wrong_pw = client.post("/api/auth/login", json={"username": "alice", "password": "wrong-password"})
    no_user = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong-password"})
    assert wrong_pw.status_code == no_user.status_code == 401
    assert wrong_pw.json() == no_user.json()


@pytest.mark.parametrize("payload", ["' OR '1'='1", "admin'--", "alice\"; DROP TABLE users; --"])
def test_sql_injection_in_login_is_inert(client, payload):
    register(client)
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"username": payload, "password": payload})
    assert r.status_code == 401
    with SessionLocal() as db:  # table still intact
        assert db.scalar(select(User).where(User.username == "alice")) is not None


def test_login_is_rate_limited(client):
    for _ in range(5):
        client.post("/api/auth/login", json={"username": "nobody", "password": "wrong-password"})
    r = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong-password"})
    assert r.status_code == 429 and "retry-after" in r.headers


def test_tampered_or_forged_token_rejected(client):
    register(client)
    good = client.cookies.get(auth.COOKIE_NAME)
    client.cookies.set(auth.COOKIE_NAME, good[:-2] + ("AA" if not good.endswith("AA") else "BB"))
    assert client.get("/api/auth/me").status_code == 401
    import jwt
    forged = jwt.encode({"sub": "1", "exp": 9999999999}, "attacker-secret-" + "y" * 40, algorithm="HS256")
    client.cookies.set(auth.COOKIE_NAME, forged)
    assert client.get("/api/auth/me").status_code == 401


def test_deleted_user_session_is_invalid(client):
    register(client)
    with SessionLocal() as db:
        db.delete(db.scalar(select(User).where(User.username == "alice")))
        db.commit()
    assert client.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("method,path", [
    ("post", "/api/upload"), ("get", "/api/papers/abc"), ("post", "/api/summarize"),
    ("post", "/api/tts"), ("post", "/api/tts/stream"), ("get", "/api/tts/stream/tok"),
    ("post", "/api/transcribe"), ("post", "/api/ask"), ("post", "/api/papers/abc/reset"),
    ("get", "/api/chats"), ("get", "/api/chats/abc"), ("delete", "/api/chats/abc"), ("get", "/api/me/usage"),
])
def test_feature_routes_require_login(client, method, path):
    r = getattr(client, method)(path)
    assert r.status_code == 401


def test_health_is_public(client):
    assert client.get("/api/health").status_code == 200


def test_cross_origin_post_blocked(client):
    r = client.post("/api/auth/login", json={"username": "a", "password": "b"},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "bad_origin"


def test_require_role(client):
    register(client)
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.username == "alice"))
    dep = auth.require_role(Role.admin)
    with pytest.raises(Exception) as exc:
        dep(u)
    assert exc.value.status_code == 403
