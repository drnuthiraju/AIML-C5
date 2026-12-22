"""Tamper-evident audit log (who / what / when / why).

Every entry stores the SHA-256 hash of the previous entry, and its own hash covers its
content plus that previous hash. Changing, deleting or re-ordering any past row breaks every
hash after it, which verify() detects and pinpoints. replay() rebuilds a workflow's timeline
purely from the log.
"""
from __future__ import annotations

import hashlib
import json
import threading

from . import db

GENESIS = "0" * 64
_lock = threading.Lock()
_listeners: list = []


def _digest(ts: float, workflow_id: str | None, actor: str, kind: str, detail: str, prev: str) -> str:
    raw = json.dumps([round(ts, 6), workflow_id or "", actor, kind, detail, prev], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def on_append(fn) -> None:
    _listeners.append(fn)


def log(kind: str, actor: str, detail: dict, workflow_id: str | None = None) -> dict:
    with _lock:
        last = db.one("SELECT hash FROM audit ORDER BY id DESC LIMIT 1")
        prev = last["hash"] if last else GENESIS
        ts = round(db.now(), 6)
        d = db.dumps(detail)
        h = _digest(ts, workflow_id, actor, kind, d, prev)
        rid = db.run("INSERT INTO audit (ts, workflow_id, actor, kind, detail, prev_hash, hash) VALUES (?,?,?,?,?,?,?)",
                     (ts, workflow_id, actor, kind, d, prev, h))
    entry = {"id": rid, "ts": ts, "workflow_id": workflow_id, "actor": actor, "kind": kind, "detail": detail, "prev_hash": prev, "hash": h}
    for fn in list(_listeners):
        try:
            fn(entry)
        except Exception:
            pass
    return entry


def verify(rows: list[dict] | None = None) -> dict:
    rows = rows if rows is not None else db.many("SELECT * FROM audit ORDER BY id")
    prev = GENESIS
    for i, r in enumerate(rows):
        if r["prev_hash"] != prev:
            return {"ok": False, "entries": len(rows), "broken_at": r["id"], "index": i, "reason": "link to the previous entry is broken (a row was deleted or re-ordered)"}
        if _digest(r["ts"], r["workflow_id"], r["actor"], r["kind"], r["detail"], r["prev_hash"]) != r["hash"]:
            return {"ok": False, "entries": len(rows), "broken_at": r["id"], "index": i, "reason": "entry content does not match its hash (it was edited)"}
        prev = r["hash"]
    return {"ok": True, "entries": len(rows), "head": prev}


def tamper_demo() -> dict:
    """Show what verification reports if one past entry is edited (done on a copy, the real log is untouched)."""
    rows = db.many("SELECT * FROM audit ORDER BY id")
    if len(rows) < 3:
        return {"ok": True, "note": "Run a workflow first; the log is too short to demonstrate."}
    victim = len(rows) // 2
    copy = [dict(r) for r in rows]
    d = json.loads(copy[victim]["detail"])
    d["tampered"] = True
    copy[victim]["detail"] = json.dumps(d)
    res = verify(copy)
    res["edited_entry"] = rows[victim]["id"]
    res["real_log"] = verify(rows)
    return res


def entries(workflow_id: str | None = None, kind: str | None = None, actor: str | None = None, q: str | None = None,
            limit: int = 300, before: int | None = None) -> list[dict]:
    sql, p = "SELECT * FROM audit WHERE 1=1", []
    if workflow_id:
        sql += " AND workflow_id = ?"
        p.append(workflow_id)
    if kind:
        sql += " AND kind = ?"
        p.append(kind)
    if actor:
        sql += " AND actor = ?"
        p.append(actor)
    if q:
        sql += " AND (detail LIKE ? OR kind LIKE ? OR actor LIKE ?)"
        p += [f"%{q}%"] * 3
    if before:
        sql += " AND id < ?"
        p.append(before)
    rows = db.many(sql + " ORDER BY id DESC LIMIT ?", p + [limit])
    for r in rows:
        r["detail"] = db.loads(r["detail"], {})
    return rows


def replay(workflow_id: str) -> dict:
    """Reconstruct a workflow (plan, every subtask's state transitions, approvals, final answer) from the log alone."""
    rows = db.many("SELECT * FROM audit WHERE workflow_id = ? ORDER BY id", (workflow_id,))
    if not rows:
        return {"workflow_id": workflow_id, "frames": [], "state": {}}
    t0 = rows[0]["ts"]
    state = {"request": None, "plan": [], "subtasks": {}, "status": "unknown", "response": None}
    frames = []
    for r in rows:
        d = db.loads(r["detail"], {})
        k = r["kind"]
        if k == "workflow.created":
            state["request"] = d.get("request")
            state["status"] = "planning"
        elif k == "plan.created":
            state["plan"] = d.get("subtasks", [])
            for s in state["plan"]:
                state["subtasks"][s["id"]] = {"id": s["id"], "agent": s["agent"], "tool": s["tool"], "title": s.get("title"), "status": "pending"}
            state["status"] = "running"
        elif k.startswith("subtask.") and d.get("subtask_id") in state["subtasks"]:
            s = state["subtasks"][d["subtask_id"]]
            s["status"] = k.split(".", 1)[1]
            if d.get("summary"):
                s["summary"] = d["summary"]
            if d.get("error") or d.get("reason"):
                s["error"] = d.get("error") or d.get("reason")
        elif k in ("workflow.completed", "workflow.failed", "workflow.partial"):
            state["status"] = k.split(".", 1)[1]
            state["response"] = d.get("summary")
        frames.append({"id": r["id"], "t": round(r["ts"] - t0, 3), "kind": k, "actor": r["actor"], "detail": d, "hash": r["hash"],
                       "snapshot": json.loads(json.dumps({"status": state["status"], "subtasks": list(state["subtasks"].values())}))})
    chain = verify()
    return {"workflow_id": workflow_id, "request": state["request"], "frames": frames, "final": state, "chain_ok": chain["ok"]}
