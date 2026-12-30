"""The Coordinator runtime: plans requests, dispatches subtasks over the message bus, resolves
dependencies, runs the approval gate, retries failures, dead-letters what cannot finish, and
aggregates the results into one response. Everything it does is written to the audit log.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import random
import re
import time
import traceback
import uuid

from .. import audit, db
from ..bus import Bus, RESULTS, DEADLETTER, create_bus, stream_for
from ..config import settings
from ..enterprise.tools import AGENTS, REGISTRY, ToolDenied, ToolError, preview, run_tool, injection_hits
from ..security.policy import Guards, can_approve, check
from .planner import REF_RE, PlanError, make_plan, levels, validate

TERMINAL = {"done", "failed", "blocked", "rejected", "skipped"}


class ResolveError(Exception):
    pass


def _get(obj, path: str):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            raise ResolveError(f"'{path}' is not available in the earlier result")
    return cur


def resolve_args(args, results: dict):
    """Replace {{tN.path}} references with values from finished subtasks."""
    if isinstance(args, dict):
        return {k: resolve_args(v, results) for k, v in args.items()}
    if isinstance(args, list):
        return [resolve_args(v, results) for v in args]
    if not isinstance(args, str):
        return args
    m = REF_RE.fullmatch(args.strip())
    if m:
        if m.group(1) not in results:
            raise ResolveError(f"{m.group(1)} has no result")
        return _get(results[m.group(1)], m.group(2))

    def sub(mm):
        if mm.group(1) not in results:
            raise ResolveError(f"{mm.group(1)} has no result")
        v = _get(results[mm.group(1)], mm.group(2))
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
    return REF_RE.sub(sub, args)


def idem_key(workflow_id: str, sid: str, tool: str, args: dict) -> str:
    return hashlib.sha256(f"{workflow_id}|{sid}|{tool}|{json.dumps(args, sort_keys=True, default=str)}".encode()).hexdigest()[:32]


class Runtime:
    def __init__(self):
        self.bus: Bus | None = None
        self.tasks: list[asyncio.Task] = []
        self.subscribers: dict[str, set[asyncio.Queue]] = {}
        self.users: dict[str, dict] = {}  # workflow_id -> requesting user
        self.guards: dict[str, Guards] = {}
        self.started = 0.0
        self.agent_stats = {a: {"processed": 0, "failed": 0, "busy": 0, "last": None, "ms": []} for a in AGENTS}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.redis_proc = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.bus = await create_bus()
        self.started = time.time()
        for a in AGENTS:
            await self.bus.ensure_group(stream_for(a), "agents")
            for n in range(2):
                self.tasks.append(asyncio.create_task(self._agent_loop(a, f"{a}-worker-{n + 1}")))
        await self.bus.ensure_group(RESULTS, "coordinator")
        await self.bus.ensure_group(DEADLETTER, "ops")
        self.tasks.append(asyncio.create_task(self._result_loop()))
        self.tasks.append(asyncio.create_task(self._watchdog()))
        audit.on_append(lambda e: self.emit(e.get("workflow_id"), {"type": "audit", "entry": e}))
        audit.log("system.started", "coordinator", {"bus": self.bus.name, "agents": list(AGENTS), "llm_mode": settings.llm_mode})
        # Workflows left running by a previous process cannot resume their in-memory state: close them honestly.
        for w in db.many("SELECT id FROM workflows WHERE status IN ('planning','running')"):
            db.run("UPDATE workflows SET status='failed', error=?, updated=? WHERE id=?", ("Interrupted by a server restart.", db.now(), w["id"]))

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        if self.bus:
            await self.bus.close()

    # ------------------------------------------------------------------ events
    def subscribe(self, key: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.subscribers.setdefault(key, set()).add(q)
        return q

    def unsubscribe(self, key: str, q: asyncio.Queue):
        self.subscribers.get(key, set()).discard(q)

    def emit(self, workflow_id: str | None, event: dict):
        event = {**event, "ts": time.time()}
        for key in (workflow_id, "*"):
            if not key:
                continue
            for q in list(self.subscribers.get(key, ())):
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    # ------------------------------------------------------------------ workflow API
    def workflow(self, wid: str) -> dict | None:
        w = db.one("SELECT * FROM workflows WHERE id = ?", (wid,))
        if not w:
            return None
        w["plan"] = db.loads(w["plan"], None)
        w["response"] = db.loads(w["response"], None)
        w["intents"] = db.loads(w["intents"], [])
        w["subtasks"] = self.subtasks(wid)
        w["approvals"] = db.many("SELECT * FROM approvals WHERE workflow_id = ? ORDER BY id", (wid,))
        for a in w["approvals"]:
            a["args"] = db.loads(a["args"], {})
        return w

    def subtasks(self, wid: str) -> list[dict]:
        rows = db.many("SELECT * FROM subtasks WHERE workflow_id = ? ORDER BY idx", (wid,))
        for r in rows:
            r["args"] = db.loads(r["args"], {})
            r["deps"] = db.loads(r["deps"], [])
            r["result"] = db.loads(r["result"], None)
        return rows

    async def submit(self, text: str, user: dict, prefer: str = "auto", guards: Guards | None = None, plan_override: dict | None = None) -> str:
        wid = uuid.uuid4().hex[:10]
        now = db.now()
        db.run("INSERT INTO workflows (id, user_id, request, status, bus, created, updated) VALUES (?,?,?,?,?,?,?)",
               (wid, user["id"], text, "planning", self.bus.name, now, now))
        self.users[wid] = user
        self.guards[wid] = guards or Guards()
        audit.log("workflow.created", f"user:{user['email']}", {"request": text, "role": user["role"], "guards_off": self.guards[wid].off()}, wid)
        self.emit(wid, {"type": "workflow", "workflow": self.workflow(wid)})
        asyncio.create_task(self._plan_and_run(wid, text, user, prefer, plan_override))
        return wid

    async def _plan_and_run(self, wid, text, user, prefer, plan_override):
        t0 = time.time()
        try:
            if plan_override:
                plan = validate(copy.deepcopy(plan_override))
                plan.update({"planner": "injected", "llm_source": "none", "routing": [], "injection": injection_hits(text)})
            else:
                plan = await asyncio.to_thread(make_plan, text, user, prefer)
        except PlanError as e:
            self._fail(wid, str(e))
            return
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._fail(wid, f"Planning failed: {e.__class__.__name__}: {e}")
            return
        plan["planning_ms"] = round((time.time() - t0) * 1000)
        plan["levels"] = levels(plan["subtasks"])
        if plan.get("injection") and self.guards[wid].injection_filter:
            audit.log("security.injection_flagged", "coordinator", {"patterns": plan["injection"], "note": "Request contains instruction-override language; the plan was checked by every policy guard."}, wid)
        rows = []
        for i, s in enumerate(plan["subtasks"]):
            rows.append((wid, s["id"], i, s["title"], s["agent"], s["tool"], db.dumps(s["args"]), db.dumps(s["deps"]), "pending"))
        db.runmany("INSERT INTO subtasks (workflow_id, id, idx, title, agent, tool, args, deps, status) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        db.run("UPDATE workflows SET status='running', planner=?, intents=?, plan=?, llm_source=?, updated=? WHERE id=?",
               (plan["planner"], db.dumps(plan.get("intents", [])), db.dumps(plan), plan.get("llm_source", ""), db.now(), wid))
        audit.log("plan.created", "coordinator", {"planner": plan["planner"], "llm_source": plan.get("llm_source"), "fallback_reason": plan.get("fallback_reason"),
                                                  "subtasks": [{k: s[k] for k in ("id", "title", "agent", "tool", "deps")} for s in plan["subtasks"]],
                                                  "planning_ms": plan["planning_ms"]}, wid)
        self.emit(wid, {"type": "workflow", "workflow": self.workflow(wid)})
        try:
            await self.dispatch_ready(wid)
        except Exception as e:  # noqa: BLE001 - e.g. the bus became unreachable
            traceback.print_exc()
            self._fail(wid, f"Dispatch failed: {e.__class__.__name__}: {e}")

    def _fail(self, wid, msg):
        db.run("UPDATE workflows SET status='failed', error=?, updated=?, finished=? WHERE id=?", (msg, db.now(), db.now(), wid))
        audit.log("workflow.failed", "coordinator", {"error": msg, "summary": msg}, wid)
        self.emit(wid, {"type": "workflow", "workflow": self.workflow(wid)})

    def _set(self, wid, sid, **fields):
        keys = ", ".join(f"{k} = ?" for k in fields)
        vals = [db.dumps(v) if k in ("result", "args") else v for k, v in fields.items()]
        db.run(f"UPDATE subtasks SET {keys} WHERE workflow_id = ? AND id = ?", (*vals, wid, sid))
        st = db.one("SELECT * FROM subtasks WHERE workflow_id = ? AND id = ?", (wid, sid))
        if st:
            st["args"], st["deps"], st["result"] = db.loads(st["args"], {}), db.loads(st["deps"], []), db.loads(st["result"], None)
            self.emit(wid, {"type": "subtask", "subtask": st})
        return st

    async def dispatch_ready(self, wid: str):
        user = self.users.get(wid) or self._load_user(wid)
        guards = self.guards.get(wid) or Guards()
        subs = self.subtasks(wid)
        by = {s["id"]: s for s in subs}
        results = {s["id"]: s["result"] for s in subs if s["status"] == "done" and s["result"]}
        changed = True
        while changed:
            changed = False
            for s in subs:
                if s["status"] != "pending":
                    continue
                dep_states = [by[d]["status"] for d in s["deps"]]
                if any(x in TERMINAL - {"done"} for x in dep_states):
                    bad = [d for d in s["deps"] if by[d]["status"] in TERMINAL - {"done"}]
                    s["status"] = "skipped"
                    self._set(wid, s["id"], status="skipped", error=f"Skipped because {', '.join(bad)} did not complete.", finished=db.now())
                    audit.log("subtask.skipped", "coordinator", {"subtask_id": s["id"], "reason": f"dependency {', '.join(bad)} did not complete"}, wid)
                    changed = True
                    continue
                if not all(x == "done" for x in dep_states):
                    continue
                try:
                    args = resolve_args(s["args"], results)
                except ResolveError as e:
                    s["status"] = "failed"
                    self._set(wid, s["id"], status="failed", error=f"Missing input: {e}", finished=db.now())
                    audit.log("subtask.failed", "coordinator", {"subtask_id": s["id"], "error": f"missing input: {e}"}, wid)
                    changed = True
                    continue
                decision = check(s["agent"], s["tool"], args, user, guards)
                audit.log("policy.checked", "policy", {"subtask_id": s["id"], "tool": s["tool"], "agent": s["agent"], "allowed": decision.allowed,
                                                       "needs_approval": decision.needs_approval, "checks": decision.checks}, wid)
                if not decision.allowed:
                    s["status"] = "blocked"
                    self._set(wid, s["id"], status="blocked", args=args, error=decision.reason, finished=db.now())
                    audit.log("subtask.blocked", "policy", {"subtask_id": s["id"], "reason": decision.reason}, wid)
                    changed = True
                    continue
                if decision.needs_approval:
                    s["status"] = "awaiting_approval"
                    self._set(wid, s["id"], status="awaiting_approval", args=args)
                    t = REGISTRY[s["tool"]]
                    aid = db.run("INSERT INTO approvals (workflow_id, subtask_id, agent, tool, args, preview, risk, requested_by, created) VALUES (?,?,?,?,?,?,?,?,?)",
                                 (wid, s["id"], s["agent"], s["tool"], db.dumps(args), preview(s["tool"], args), t.risk, user["id"], db.now()))
                    audit.log("approval.requested", "policy", {"subtask_id": s["id"], "approval_id": aid, "tool": s["tool"], "preview": preview(s["tool"], args)}, wid)
                    self.emit(wid, {"type": "approval", "approval_id": aid})
                    continue
                await self._send(wid, s, args, user, guards)
        await self._maybe_finish(wid)

    async def _send(self, wid, s, args, user, guards: Guards, attempt: int | None = None):
        row = db.one("SELECT attempts FROM subtasks WHERE workflow_id=? AND id=?", (wid, s["id"]))
        attempt = attempt or (row["attempts"] + 1 if row else 1)
        key = idem_key(wid, s["id"], s["tool"], args)
        msg = {"type": "task", "workflow_id": wid, "subtask_id": s["id"], "agent": s["agent"], "tool": s["tool"], "args": args, "attempt": attempt,
               "idem_key": key, "user": {k: user.get(k) for k in ("id", "name", "email", "role", "emp_code")},
               "guards": {"agent_permissions": guards.agent_permissions, "data_guards": guards.data_guards}}
        s["status"] = "queued"
        self._set(wid, s["id"], status="queued", args=args, attempts=attempt, idem_key=key, queued=db.now(), error=None)
        mid = await self.bus.publish(stream_for(s["agent"]), msg, "coordinator", s["agent"])
        audit.log("subtask.queued", "coordinator", {"subtask_id": s["id"], "agent": s["agent"], "tool": s["tool"], "attempt": attempt, "msg_id": mid, "idem_key": key}, wid)
        self.emit(wid, {"type": "bus", "message": {"stream": stream_for(s["agent"]), "msg_id": mid, "from": "coordinator", "to": s["agent"], "kind": "task", "subtask_id": s["id"]}})

    async def _maybe_finish(self, wid: str):
        w = db.one("SELECT status, created FROM workflows WHERE id = ?", (wid,))
        if not w or w["status"] in ("completed", "partial", "failed"):
            return
        subs = self.subtasks(wid)
        states = [s["status"] for s in subs]
        if not subs:
            return
        if all(x in TERMINAL for x in states):
            resp = aggregate(subs)
            status = resp["status"]
            db.run("UPDATE workflows SET status=?, response=?, updated=?, finished=? WHERE id=?", (status, db.dumps(resp), db.now(), db.now(), wid))
            audit.log(f"workflow.{status}", "coordinator", {"summary": resp["headline"], "counts": resp["counts"], "latency_ms": round((db.now() - w["created"]) * 1000)}, wid)
            self.emit(wid, {"type": "workflow", "workflow": self.workflow(wid)})
        elif "awaiting_approval" in states and all(x in TERMINAL | {"awaiting_approval", "pending"} for x in states):
            resp = aggregate(subs)
            db.run("UPDATE workflows SET status='awaiting_approval', response=?, updated=? WHERE id=?", (db.dumps(resp), db.now(), wid))
            self.emit(wid, {"type": "workflow", "workflow": self.workflow(wid)})

    def _load_user(self, wid):
        w = db.one("SELECT user_id FROM workflows WHERE id = ?", (wid,))
        u = db.one("SELECT id, name, email, role, employee_code AS emp_code FROM users WHERE id = ?", (w["user_id"],)) if w else None
        u = u or {"id": 0, "name": "unknown", "email": "", "role": "employee"}
        self.users[wid] = u
        return u

    # ------------------------------------------------------------------ approvals
    async def decide(self, approval_id: int, user: dict, approve: bool, reason: str = "") -> dict:
        a = db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if not a:
            raise ValueError("Approval not found.")
        if a["status"] != "pending":
            raise ValueError(f"This request was already {a['status']}.")
        ok, why = can_approve(user, a["tool"], a["requested_by"])
        if not ok:
            audit.log("approval.denied", f"user:{user['email']}", {"approval_id": approval_id, "reason": why}, a["workflow_id"])
            raise PermissionError(why)
        wid, sid = a["workflow_id"], a["subtask_id"]
        db.run("UPDATE approvals SET status=?, decided_by=?, decided_at=?, reason=? WHERE id=?",
               ("approved" if approve else "rejected", user["id"], db.now(), reason, approval_id))
        audit.log("approval.approved" if approve else "approval.rejected", f"user:{user['email']}",
                  {"approval_id": approval_id, "subtask_id": sid, "tool": a["tool"], "reason": reason,
                   "self_approved": a["requested_by"] == user["id"]}, wid)
        if approve:
            s = next(x for x in self.subtasks(wid) if x["id"] == sid)
            await self._send(wid, s, db.loads(a["args"], {}), self.users.get(wid) or self._load_user(wid), self.guards.get(wid) or Guards())
        else:
            self._set(wid, sid, status="rejected", error=f"Rejected by {user['name']}" + (f": {reason}" if reason else ""), finished=db.now())
            audit.log("subtask.rejected", f"user:{user['email']}", {"subtask_id": sid, "reason": reason}, wid)
            db.run("UPDATE workflows SET status='running' WHERE id=? AND status='awaiting_approval'", (wid,))
            await self.dispatch_ready(wid)
        self.emit(wid, {"type": "approval", "approval_id": approval_id})
        return db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))

    # ------------------------------------------------------------------ agents
    async def _agent_loop(self, agent: str, consumer: str):
        stream = stream_for(agent)
        last_reclaim = time.time()
        while True:
            try:
                msgs = await self.bus.read(stream, "agents", consumer, block_ms=800, count=2)
                if time.time() - last_reclaim > 2:
                    last_reclaim = time.time()
                    stale = await self.bus.reclaim(stream, "agents", consumer, int(settings.agent_timeout_s * 1000 * 1.5))
                    for mid, m in stale:
                        audit.log("bus.redelivered", agent, {"subtask_id": m.get("subtask_id"), "msg_id": mid, "note": "un-acknowledged message reclaimed by another worker"}, m.get("workflow_id"))
                    msgs += stale
                for mid, m in msgs:
                    asyncio.create_task(self._handle(agent, consumer, stream, mid, m))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                await asyncio.sleep(1)

    async def _handle(self, agent, consumer, stream, mid, m):
        wid, sid = m.get("workflow_id"), m.get("subtask_id")
        st = self.agent_stats[agent]
        st["busy"] += 1
        t0 = time.time()
        reply = {"workflow_id": wid, "subtask_id": sid, "agent": agent, "attempt": m.get("attempt"), "worker": consumer, "msg_id": mid}
        try:
            await self.bus.publish(RESULTS, {**reply, "type": "started"}, agent, "coordinator")
            guards = m.get("guards") or {}
            tool = m.get("tool")
            # Defence in depth: the agent itself refuses tools outside its allow-list.
            if guards.get("agent_permissions", True) and REGISTRY.get(tool) and REGISTRY[tool].agent != agent:
                await self.bus.publish(RESULTS, {**reply, "type": "blocked", "error": f"{AGENTS[agent]['name']} refused {tool}: not in its allow-list."}, agent, "coordinator")
                await self.bus.ack(stream, "agents", mid)
                return
            key = m.get("idem_key")
            prior = db.one("SELECT result FROM idempotency WHERE key = ?", (key,)) if key else None
            if prior and prior["result"] != "in-progress":
                await self.bus.publish(RESULTS, {**reply, "type": "result", "output": json.loads(prior["result"]), "deduplicated": True}, agent, "coordinator")
                await self.bus.ack(stream, "agents", mid)
                return
            if prior:  # another worker is executing the same action right now
                await self.bus.ack(stream, "agents", mid)
                return
            chaos = db.one("SELECT * FROM chaos WHERE agent = ?", (agent,)) or {"fail_rate": 0, "timeout_rate": 0, "extra_latency_ms": 0}
            if chaos["extra_latency_ms"]:
                await asyncio.sleep(chaos["extra_latency_ms"] / 1000)
            if random.random() < chaos["timeout_rate"]:
                # Simulated crash: no result and no acknowledgement. The coordinator's timeout and
                # the bus re-delivery recover it; idempotency stops a double execution.
                audit.log("chaos.timeout_injected", agent, {"subtask_id": sid, "attempt": m.get("attempt")}, wid)
                return
            if random.random() < chaos["fail_rate"]:
                audit.log("chaos.failure_injected", agent, {"subtask_id": sid, "attempt": m.get("attempt")}, wid)
                raise ConnectionError("Injected transient tool failure (chaos test).")
            if key:
                db.run("INSERT OR IGNORE INTO idempotency (key, workflow_id, result, created) VALUES (?,?,?,?)", (key, wid, "in-progress", db.now()))
            ctx = {**(m.get("user") or {}), "workflow_id": wid, "data_guards": guards.get("data_guards", True)}
            try:
                out = await asyncio.to_thread(run_tool, tool, m.get("args") or {}, ctx)
            except Exception:
                if key:
                    db.run("DELETE FROM idempotency WHERE key = ? AND result = 'in-progress'", (key,))
                raise
            if key:
                db.run("UPDATE idempotency SET result = ? WHERE key = ?", (db.dumps(out), key))
            ms = round((time.time() - t0) * 1000)
            st["processed"] += 1
            st["ms"] = (st["ms"] + [ms])[-50:]
            await self.bus.publish(RESULTS, {**reply, "type": "result", "output": out, "ms": ms}, agent, "coordinator")
            await self.bus.ack(stream, "agents", mid)
        except ToolDenied as e:
            await self.bus.publish(RESULTS, {**reply, "type": "blocked", "error": str(e)}, agent, "coordinator")
            await self.bus.ack(stream, "agents", mid)
        except ToolError as e:
            st["failed"] += 1
            await self.bus.publish(RESULTS, {**reply, "type": "failed", "error": str(e)}, agent, "coordinator")
            await self.bus.ack(stream, "agents", mid)
        except Exception as e:  # noqa: BLE001 - transient: retried by the coordinator
            st["failed"] += 1
            await self.bus.publish(RESULTS, {**reply, "type": "error", "error": f"{e.__class__.__name__}: {e}"}, agent, "coordinator")
            await self.bus.ack(stream, "agents", mid)
        finally:
            st["busy"] -= 1
            st["last"] = time.time()

    # ------------------------------------------------------------------ results
    async def _result_loop(self):
        while True:
            try:
                msgs = await self.bus.read(RESULTS, "coordinator", "coordinator-1", block_ms=800, count=10)
                for mid, m in msgs:
                    try:
                        await self._on_result(m)
                    except Exception:  # noqa: BLE001
                        traceback.print_exc()
                    await self.bus.ack(RESULTS, "coordinator", mid)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                await asyncio.sleep(1)

    async def _on_result(self, m: dict):
        wid, sid, kind = m.get("workflow_id"), m.get("subtask_id"), m.get("type")
        row = db.one("SELECT * FROM subtasks WHERE workflow_id = ? AND id = ?", (wid, sid))
        if not row:
            return
        self.emit(wid, {"type": "bus", "message": {"stream": RESULTS, "from": m.get("agent"), "to": "coordinator", "kind": kind, "subtask_id": sid}})
        if row["status"] in TERMINAL:
            if kind in ("result", "failed", "error", "blocked"):
                audit.log("subtask.duplicate_ignored", "coordinator", {"subtask_id": sid, "attempt": m.get("attempt"), "kind": kind,
                                                                         "note": "late or repeated result for a finished subtask"}, wid)
            return
        if kind == "started":
            if m.get("attempt") == row["attempts"]:
                self._set(wid, sid, status="running", started=db.now())
                audit.log("subtask.running", m.get("agent"), {"subtask_id": sid, "attempt": m.get("attempt"), "worker": m.get("worker")}, wid)
            return
        if kind == "result":
            out = m.get("output") or {}
            self._set(wid, sid, status="done", result=out, finished=db.now(), error=None)
            audit.log("subtask.done", m.get("agent"), {"subtask_id": sid, "summary": out.get("summary"), "deduplicated": bool(m.get("deduplicated")),
                                                        "attempt": m.get("attempt"), "ms": m.get("ms")}, wid)
            await self.dispatch_ready(wid)
        elif kind == "failed":
            self._set(wid, sid, status="failed", error=m.get("error"), finished=db.now())
            audit.log("subtask.failed", m.get("agent"), {"subtask_id": sid, "error": m.get("error")}, wid)
            await self.dispatch_ready(wid)
        elif kind == "blocked":
            self._set(wid, sid, status="blocked", error=m.get("error"), finished=db.now())
            audit.log("subtask.blocked", m.get("agent"), {"subtask_id": sid, "reason": m.get("error")}, wid)
            await self.dispatch_ready(wid)
        elif kind == "error":
            if m.get("attempt") != row["attempts"]:
                return
            await self._retry_or_deadletter(wid, row, m.get("error") or "error")

    async def _retry_or_deadletter(self, wid, row, error):
        sid = row["id"]
        if row["attempts"] <= settings.max_retries:
            backoff = 0.4 * (2 ** (row["attempts"] - 1))
            audit.log("subtask.retry", "coordinator", {"subtask_id": sid, "attempt": row["attempts"], "error": error, "backoff_s": backoff}, wid)
            self._set(wid, sid, status="retrying", error=error)
            await asyncio.sleep(backoff)
            s = {"id": sid, "agent": row["agent"], "tool": row["tool"]}
            await self._send(wid, s, db.loads(row["args"], {}), self.users.get(wid) or self._load_user(wid), self.guards.get(wid) or Guards(), row["attempts"] + 1)
        else:
            payload = {"workflow_id": wid, "subtask_id": sid, "agent": row["agent"], "tool": row["tool"], "args": db.loads(row["args"], {}), "error": error, "attempts": row["attempts"]}
            await self.bus.publish(DEADLETTER, {"type": "dead_letter", **payload}, "coordinator", "ops")
            db.run("INSERT INTO dead_letters (ts, workflow_id, subtask_id, agent, reason, payload) VALUES (?,?,?,?,?,?)",
                   (db.now(), wid, sid, row["agent"], error, db.dumps(payload)))
            self._set(wid, sid, status="failed", error=f"Gave up after {row['attempts']} attempts: {error}", finished=db.now())
            audit.log("subtask.dead_lettered", "coordinator", {"subtask_id": sid, "attempts": row["attempts"], "error": error}, wid)
            await self.dispatch_ready(wid)

    async def _watchdog(self):
        while True:
            try:
                await asyncio.sleep(1)
                cutoff = db.now() - settings.agent_timeout_s
                for row in db.many("SELECT * FROM subtasks WHERE status IN ('queued','running') AND queued < ?", (cutoff,)):
                    audit.log("subtask.timeout", "coordinator", {"subtask_id": row["id"], "attempt": row["attempts"], "after_s": settings.agent_timeout_s}, row["workflow_id"])
                    await self._retry_or_deadletter(row["workflow_id"], row, f"timed out after {settings.agent_timeout_s:.0f}s")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    # ------------------------------------------------------------------ status
    async def agents_status(self) -> list[dict]:
        out = []
        for a, meta in AGENTS.items():
            st = self.agent_stats[a]
            q = await self.bus.stats(stream_for(a), "agents")
            chaos = db.one("SELECT * FROM chaos WHERE agent = ?", (a,)) or {"fail_rate": 0, "timeout_rate": 0, "extra_latency_ms": 0}
            agg = db.one("SELECT COUNT(*) n, SUM(status='done') ok, SUM(status IN ('failed')) bad, SUM(status='blocked') blocked, "
                         "AVG(CASE WHEN status='done' THEN (finished - queued) * 1000 END) ms FROM subtasks WHERE agent = ?", (a,))
            out.append({"id": a, **meta, "tools": [t.spec() for t in REGISTRY.values() if t.agent == a], "queue": q, "busy": st["busy"],
                        "processed_session": st["processed"], "failed_session": st["failed"], "last_active": st["last"],
                        "workers": 2, "total": agg["n"] or 0, "done": agg["ok"] or 0, "failed": agg["bad"] or 0, "blocked": agg["blocked"] or 0,
                        "avg_ms": round(agg["ms"] or 0), "chaos": {k: chaos[k] for k in ("fail_rate", "timeout_rate", "extra_latency_ms")},
                        "status": "busy" if st["busy"] else "idle"})
        return out


def aggregate(subs: list[dict]) -> dict:
    """Merge subtask results into one response (deterministic: no extra LLM call)."""
    counts = {}
    for s in subs:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    done = counts.get("done", 0)
    n = len(subs)
    waiting = counts.get("awaiting_approval", 0)
    bad = n - done - waiting - counts.get("pending", 0)
    actions = [s for s in subs if s["status"] == "done" and REGISTRY[s["tool"]].effect in ("write", "draft")]
    if waiting:
        status = "awaiting_approval"
        headline = f"{done} of {n} steps done; {waiting} waiting for approval."
    elif done == n:
        status = "completed"
        headline = f"All {n} steps completed" + (f", including {len(actions)} approved action(s)." if actions else ".")
    elif done:
        status = "partial"
        headline = f"{done} of {n} steps completed; {bad} could not run (see below)."
    else:
        status = "failed"
        headline = "None of the steps could be completed."
    sections = []
    for s in subs:
        r = s.get("result") or {}
        sections.append({"id": s["id"], "title": s["title"], "agent": s["agent"], "tool": s["tool"], "status": s["status"],
                         "summary": r.get("summary") if s["status"] == "done" else None, "error": s.get("error")})
    return {"status": status, "headline": headline, "counts": counts, "sections": sections,
            "actions": [{"id": s["id"], "title": s["title"], "summary": (s.get("result") or {}).get("summary")} for s in actions],
            "next_steps": ["Approve or reject the waiting actions in the Approvals queue."] if waiting else
                          (["Check the blocked or failed steps; they explain what was refused and why."] if bad else [])}


runtime = Runtime()
