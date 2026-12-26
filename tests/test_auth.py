"""Tests for backend.auth (registration, login, PBKDF2 hashing, JWT sessions, logout)."""
from __future__ import annotations

import secrets
import time
from dataclasses import replace

import jwt
import pytest
from fastapi import HTTPException, Response
from starlette.requests import Request

from backend import auth, db


def _req(headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw_headers.append((b"cookie", cookie_hdr.encode()))
    scope = {"type": "http", "method": "GET", "path": "/", "headers": raw_headers}
    return Request(scope)


@pytest.fixture
def isolated_auth_db(tmp_path, monkeypatch):
    database = db.Database(tmp_path / "auth.db")
    database.run(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            role TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            employee_code TEXT,
            pw_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            created REAL NOT NULL
        )"""
    )
    database.run(
        """CREATE TABLE IF NOT EXISTS revoked_tokens (
            jti TEXT PRIMARY KEY,
            revoked REAL NOT NULL
        )"""
    )
    monkeypatch.setattr(db, "one", database.one)
    monkeypatch.setattr(db, "many", database.many)
    monkeypatch.setattr(db, "run", database.run)
    monkeypatch.setattr(auth, "settings", replace(auth.settings, jwt_secret=secrets.token_urlsafe(32)))
    yield database
    database.conn.close()


def test_password_hash_is_salted_and_deterministic():
    salt1 = secrets.token_hex(16)
    salt2 = secrets.token_hex(16)
    h1 = auth._hash("SecretPass123", salt1)
    assert h1 == auth._hash("SecretPass123", salt1)
    assert h1 != auth._hash("SecretPass123", salt2)
    assert h1 != auth._hash("OtherPass123", salt1)
    assert len(h1) == 64


def test_register_and_login_success(isolated_auth_db):
    user = auth.register("Rohan Mehta", "Rohan@WorkMesh.in", "StrongPass9!", role="engineer")
    assert user["email"] == "rohan@workmesh.in"
    assert user["role"] == "engineer"
    assert "pw_hash" not in user and "salt" not in user

    logged_in = auth.login("rohan@workmesh.in", "StrongPass9!")
    assert logged_in["id"] == user["id"]
    assert logged_in["email"] == "rohan@workmesh.in"


def test_register_validation_and_admin_downgrade(isolated_auth_db):
    with pytest.raises(HTTPException) as exc:
        auth.register("", "bad@example.com", "StrongPass9!")
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        auth.register("Alice", "not-an-email", "StrongPass9!")
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        auth.register("Alice", "alice@workmesh.in", "short")
    assert exc.value.status_code == 400

    # Self-registration as admin must be downgraded to employee.
    u = auth.register("Sneaky", "sneaky@workmesh.in", "StrongPass9!", role="admin")
    assert u["role"] == "employee"

    # Duplicate email must return 409.
    with pytest.raises(HTTPException) as exc:
        auth.register("Dup", "sneaky@workmesh.in", "StrongPass9!")
    assert exc.value.status_code == 409


def test_login_rejects_wrong_credentials(isolated_auth_db):
    auth.register("Bob", "bob@workmesh.in", "ValidPass9!")
    with pytest.raises(HTTPException) as exc:
        auth.login("bob@workmesh.in", "WrongPass9!")
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        auth.login("nobody@workmesh.in", "ValidPass9!")
    assert exc.value.status_code == 401


def test_session_bearer_cookie_and_logout_revocation(isolated_auth_db):
    user = auth.register("Priya", "priya@workmesh.in", "ValidPass9!", role="hr_manager")
    resp = Response()
    token = auth.start_session(resp, user)
    assert token
    assert auth.COOKIE in resp.headers.get("set-cookie", "")

    # Valid Bearer header
    me_bearer = auth.current_user(_req(headers={"Authorization": f"Bearer {token}"}))
    assert me_bearer["email"] == "priya@workmesh.in"
    assert me_bearer["jti"]

    # Valid cookie
    me_cookie = auth.current_user(_req(cookies={auth.COOKIE: token}))
    assert me_cookie["id"] == user["id"]

    # Missing token
    with pytest.raises(HTTPException) as exc:
        auth.current_user(_req())
    assert exc.value.status_code == 401

    # Invalid token
    with pytest.raises(HTTPException) as exc:
        auth.current_user(_req(headers={"Authorization": "Bearer not.a.jwt"}))
    assert exc.value.status_code == 401

    # Logout revokes the token jti
    logout_resp = Response()
    auth.logout(_req(headers={"Authorization": f"Bearer {token}"}), logout_resp)
    with pytest.raises(HTTPException) as exc:
        auth.current_user(_req(headers={"Authorization": f"Bearer {token}"}))
    assert exc.value.status_code == 401


def test_expired_token_rejected(isolated_auth_db):
    user = auth.register("Expired", "exp@workmesh.in", "ValidPass9!")
    now = int(time.time())
    tok = jwt.encode(
        {"sub": str(user["id"]), "role": user["role"], "iat": now - 100, "exp": now - 10, "jti": "exp-1"},
        auth.settings.jwt_secret,
        algorithm="HS256",
    )
    with pytest.raises(HTTPException) as exc:
        auth.current_user(_req(headers={"Authorization": f"Bearer {tok}"}))
    assert exc.value.status_code == 401


def test_ensure_demo_users_creates_all_roles(isolated_auth_db):
    auth.ensure_demo_users()
    rows = db.many("SELECT email, role FROM users")
    emails = {r["email"] for r in rows}
    expected = {u[0] for u in auth.DEMO_USERS}
    assert expected == emails
    # Calling twice must be idempotent.
    auth.ensure_demo_users()
    assert len(db.many("SELECT id FROM users")) == len(auth.DEMO_USERS)
