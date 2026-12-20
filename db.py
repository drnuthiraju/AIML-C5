"""Application storage: one local SQLite file (data/relay.db), no server.

The mock enterprise systems (HR, payroll, finance, warehouse, tickets, mail) live in a
separate file, data/enterprise.db (see backend/enterprise/seed.py).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    employee_code TEXT,
    pw_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS revoked_tokens (jti TEXT PRIMARY KEY, revoked REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workflows (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    request TEXT NOT NULL,
    status TEXT NOT NULL,
    planner TEXT NOT NULL DEFAULT '',
    intents TEXT NOT NULL DEFAULT '[]',
    plan TEXT,
    response TEXT,
    error TEXT,
    bus TEXT NOT NULL DEFAULT '',
    llm_source TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    updated REAL NOT NULL,
    finished REAL
);
CREATE TABLE IF NOT EXISTS subtasks (
    workflow_id TEXT NOT NULL,
    id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    title TEXT NOT NULL,
    agent TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    deps TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    idem_key TEXT,
    queued REAL,
    started REAL,
    finished REAL,
    PRIMARY KEY (workflow_id, id)
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    preview TEXT NOT NULL DEFAULT '',
    risk TEXT NOT NULL DEFAULT 'medium',
    requested_by INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_by INTEGER,
    decided_at REAL,
    reason TEXT,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    workflow_id TEXT,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_wf ON audit(workflow_id);
CREATE TABLE IF NOT EXISTS bus_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    backend TEXT NOT NULL,
    stream TEXT NOT NULL,
    msg_id TEXT NOT NULL,
    workflow_id TEXT,
    subtask_id TEXT,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS bus_wf ON bus_log(workflow_id);
CREATE TABLE IF NOT EXISTS idempotency (key TEXT PRIMARY KEY, workflow_id TEXT, result TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    workflow_id TEXT,
    subtask_id TEXT,
    agent TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chaos (
    agent TEXT PRIMARY KEY,
    fail_rate REAL NOT NULL DEFAULT 0,
    timeout_rate REAL NOT NULL DEFAULT 0,
    extra_latency_ms INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    source TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS llm_cache (key TEXT PRIMARY KEY, response TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS demo_cache (sig TEXT PRIMARY KEY, response TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS redteam_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, user_id INTEGER, summary TEXT NOT NULL, results TEXT NOT NULL);
"""


class Database:
    """Small thread-safe wrapper around one sqlite3 connection."""

    def __init__(self, path: Path, schema: str = ""):
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        if schema:
            self.conn.executescript(schema)
            self.conn.commit()

    def run(self, sql: str, params: tuple | list = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur.lastrowid

    def runmany(self, sql: str, rows: list) -> None:
        with self._lock:
            self.conn.executemany(sql, rows)
            self.conn.commit()

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        with self._lock:
            row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def many(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def script(self, sql: str) -> None:
        with self._lock:
            self.conn.executescript(sql)
            self.conn.commit()


app_db = Database(settings.db_path, SCHEMA)

run, runmany, one, many = app_db.run, app_db.runmany, app_db.one, app_db.many


def now() -> float:
    return time.time()


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def loads(text: str | None, default=None):
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return default
