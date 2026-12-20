"""Accounts, roles and JWT sessions.

Passwords are stored as salted PBKDF2-SHA256 hashes (200,000 rounds). Signing in issues an
HS256 JWT (7 days) kept in an httpOnly cookie; API clients may send "Authorization: Bearer".
Logging out revokes the token. Demo accounts (one per role) are created on first start.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

import jwt
from fastapi import HTTPException, Request, Response

from . import db
from .config import settings
from .security.policy import ROLES

COOKIE = "relay_token"
DAYS = 7
DEMO_PASSWORD = "Relay@2026"
DEMO_USERS = [
    ("admin@workmesh.in", "Anita Rao", "admin", "Operations Director", None),
    ("hr@workmesh.in", "Lakshmi Menon", "hr_manager", "HR Manager", None),
    ("finance@workmesh.in", "Nandini Iyer", "finance_manager", "Finance Manager", None),
    ("engineer@workmesh.in", "Karthik Iyer", "engineer", "Senior Software Engineer", "WM1002"),
    ("support@workmesh.in", "Deepika Nair", "support_lead", "Support Lead", None),
    ("employee@workmesh.in", "Tanvi Das", "employee", "QA Engineer", "WM1004"),
]


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()


def ensure_demo_users() -> None:
    from .enterprise.tools import ent
    for email, name, role, title, code in DEMO_USERS:
        if db.one("SELECT id FROM users WHERE email = ?", (email,)):
            continue
        if role == "finance_manager":
            head = ent.one("SELECT head FROM departments WHERE name = 'Finance'")
            name = head["head"] if head else name
        if role == "hr_manager":
            head = ent.one("SELECT head FROM departments WHERE name = 'Human Resources'")
            name = head["head"] if head else name
        if role == "support_lead":
            head = ent.one("SELECT head FROM departments WHERE name = 'Customer Support'")
            name = head["head"] if head else name
        if code:
            e = ent.one("SELECT name, title FROM employees WHERE emp_code = ?", (code,))
            if e:
                name, title = e["name"], e["title"]
        else:
            e = ent.one("SELECT emp_code FROM employees WHERE name = ?", (name,))
            code = e["emp_code"] if e else None
        salt = secrets.token_hex(16)
        db.run("INSERT INTO users (email, name, role, title, employee_code, pw_hash, salt, created) VALUES (?,?,?,?,?,?,?,?)",
               (email, name, role, title, code, _hash(DEMO_PASSWORD, salt), salt, db.now()))


def public(u: dict) -> dict:
    return {"id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"], "role_label": ROLES.get(u["role"], {}).get("label", u["role"]),
            "title": u.get("title", ""), "emp_code": u.get("employee_code") or u.get("emp_code")}


def register(name: str, email: str, password: str, role: str = "employee") -> dict:
    email = (email or "").strip().lower()
    if not name.strip() or "@" not in email:
        raise HTTPException(400, "Please enter your name and a valid email.")
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if role not in ROLES or role == "admin":
        role = "employee"
    if db.one("SELECT id FROM users WHERE email = ?", (email,)):
        raise HTTPException(409, "An account with this email already exists.")
    salt = secrets.token_hex(16)
    uid = db.run("INSERT INTO users (email, name, role, title, pw_hash, salt, created) VALUES (?,?,?,?,?,?,?)",
                 (email, name.strip(), role, ROLES[role]["label"], _hash(password, salt), salt, db.now()))
    return public(db.one("SELECT * FROM users WHERE id = ?", (uid,)))


def login(email: str, password: str) -> dict:
    u = db.one("SELECT * FROM users WHERE email = ?", ((email or "").strip().lower(),))
    if not u or not hmac.compare_digest(u["pw_hash"], _hash(password or "", u["salt"])):
        raise HTTPException(401, "Email or password is incorrect.")
    return public(u)


def start_session(response: Response, user: dict) -> str:
    now = int(time.time())
    token = jwt.encode({"sub": str(user["id"]), "role": user["role"], "iat": now, "exp": now + DAYS * 86400, "jti": secrets.token_urlsafe(12)},
                       settings.jwt_secret, algorithm="HS256")
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=DAYS * 86400, path="/")
    return token


def _token(request: Request) -> str | None:
    h = request.headers.get("authorization") or ""
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return request.cookies.get(COOKIE)


def current_user(request: Request) -> dict:
    tok = _token(request)
    if not tok:
        raise HTTPException(401, "Please sign in.")
    try:
        claims = jwt.decode(tok, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Your session has expired. Please sign in again.")
    if db.one("SELECT 1 FROM revoked_tokens WHERE jti = ?", (claims.get("jti"),)):
        raise HTTPException(401, "You have signed out. Please sign in again.")
    u = db.one("SELECT * FROM users WHERE id = ?", (int(claims["sub"]),))
    if not u:
        raise HTTPException(401, "Account not found.")
    out = public(u)
    out["jti"] = claims.get("jti")
    return out


def logout(request: Request, response: Response) -> None:
    tok = _token(request)
    if tok:
        try:
            claims = jwt.decode(tok, settings.jwt_secret, algorithms=["HS256"])
            db.run("INSERT OR IGNORE INTO revoked_tokens (jti, revoked) VALUES (?,?)", (claims.get("jti"), db.now()))
        except jwt.PyJWTError:
            pass
    response.delete_cookie(COOKIE, path="/")
