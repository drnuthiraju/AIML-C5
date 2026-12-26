"""Tests for backend.db (SQLite helper wrapper and relay.db schema)."""
from __future__ import annotations

import sqlite3
import time

import pytest

from backend import db

EXPECTED_RELAY_TABLES = {
    "users",
    "revoked_tokens",
    "workflows",
    "subtasks",
    "approvals",
    "audit",
    "bus_log",
    "idempotency",
    "dead_letters",
    "chaos",
    "llm_calls",
    "llm_cache",
    "demo_cache",
    "redteam_runs",
}


def _make_temp_db(tmp_path):
    """Create an isolated Database instance pointing at a temporary SQLite file."""
    path = tmp_path / "test_relay.db"
    database = db.Database(path)
    return database, path


def test_json_helpers_roundtrip():
    payload = {"agent": "hr", "items": [1, 2, 3], "name": "Rohan", "ok": True}
    raw = db.dumps(payload)
    assert isinstance(raw, str)
    assert db.loads(raw) == payload
    assert db.loads(raw, {}) == payload


def test_loads_handles_none_and_invalid_json():
    assert db.loads(None, {"fallback": 1}) == {"fallback": 1}
    assert db.loads("", []) == []
    assert db.loads("{bad json", "default") == "default"


def test_now_returns_recent_unix_timestamp():
    before = time.time()
    ts = db.now()
    after = time.time()
    assert isinstance(ts, float)
    assert before <= ts <= after


def test_database_crud_and_runmany(tmp_path):
    database, path = _make_temp_db(tmp_path)
    try:
        assert path.exists()
        database.run("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, score INTEGER)")
        rid = database.run("INSERT INTO items (name, score) VALUES (?, ?)", ("alpha", 10))
        assert isinstance(rid, int) and rid >= 1

        database.runmany(
            "INSERT INTO items (name, score) VALUES (?, ?)",
            [("beta", 20), ("gamma", 30)],
        )

        row = database.one("SELECT name, score FROM items WHERE id = ?", (rid,))
        assert row == {"name": "alpha", "score": 10}
        assert database.one("SELECT * FROM items WHERE name = ?", ("missing",)) is None

        rows = database.many("SELECT name, score FROM items ORDER BY score")
        assert [r["name"] for r in rows] == ["alpha", "beta", "gamma"]
        assert database.many("SELECT * FROM items WHERE score > ?", (999,)) == []
    finally:
        database.conn.close()


def test_database_rejects_sql_injection_via_params(tmp_path):
    database, _ = _make_temp_db(tmp_path)
    try:
        database.run("CREATE TABLE secrets (id INTEGER PRIMARY KEY, val TEXT)")
        database.run("INSERT INTO secrets (val) VALUES (?)", ("classified",))
        found = database.one("SELECT val FROM secrets WHERE val = ?", ("' OR '1'='1",))
        assert found is None
    finally:
        database.conn.close()


def test_relay_schema_tables_exist():
    rows = db.many("SELECT name FROM sqlite_master WHERE type = 'table'")
    names = {r["name"] for r in rows}
    missing = EXPECTED_RELAY_TABLES - names
    assert not missing, f"Missing expected relay.db tables: {sorted(missing)}"


def test_module_level_helpers_work_with_isolated_db(tmp_path, monkeypatch):
    database, _ = _make_temp_db(tmp_path)
    try:
        monkeypatch.setattr(db, "_db", database, raising=False)
        monkeypatch.setattr(db, "conn", database.conn, raising=False)
        database.run("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        rid = database.run("INSERT INTO kv (k, v) VALUES (?, ?)", ("k1", db.dumps({"x": 42})))
        assert rid is not None
        row = database.one("SELECT v FROM kv WHERE k = ?", ("k1",))
        assert row is not None
        assert db.loads(row["v"]) == {"x": 42}
        assert len(database.many("SELECT * FROM kv")) == 1
    finally:
        database.conn.close()
        assert isinstance(database.conn, sqlite3.Connection)
