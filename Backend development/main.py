"""Relay: Multi-Agent AI Business Assistant. FastAPI app: API under /api, built UI served at /."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import audit, auth, db, llm
from .config import ROOT, settings
from .coordinator.engine import runtime
from .coordinator.planner import make_plan, PlanError
from .enterprise.tools import AGENTS, REGISTRY, ent, mask
from .router.model import router
from .security import policy
from .security.redteam import run_suite


@asynccontextmanager
async def lifespan(app: FastAPI):
    auth.ensure_demo_users()
    await asyncio.to_thread(router.train)
    await runtime.start()
    yield
    await runtime.stop()


app = FastAPI(title="Relay - Multi-Agent Business Assistant", version="1.0.0", lifespan=lifespan)
User = Depends(auth.current_user)


def need(user: dict, *roles: str):
    if user["role"] not in roles:
        raise HTTPException(403, "Your role cannot open this page.")


# ----------------------------------------------------------------------------- auth

class LoginIn(BaseModel):
    email: str
    password: str


class RegisterIn(BaseModel):
    name: str
    email: str
    password: str
    role: str = "employee"


@app.post("/api/auth/login")
def login(body: LoginIn, response: Response):
    u = auth.login(body.email, body.password)
    token = auth.start_session(response, u)
    audit.log("auth.login", f"user:{u['email']}", {"role": u["role"]})
    return {"user": u, "token": token}


@app.post("/api/auth/register")
def register(body: RegisterIn, response: Response):
    u = auth.register(body.name, body.email, body.password, body.role)
    token = auth.start_session(response, u)
    audit.log("auth.registered", f"user:{u['email']}", {"role": u["role"]})
    return {"user": u, "token": token}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    auth.logout(request, response)
    return {"ok": True}


@app.get("/api/auth/session")
def session(request: Request):
    """The signed-in user, or null (200 either way, so a signed-out page load logs no error)."""
    try:
        u = auth.current_user(request)
    except HTTPException:
        return {"user": None}
    return {"user": {k: v for k, v in u.items() if k != "jti"}}


@app.get("/api/auth/me")
def me(user: dict = User):
    return {k: v for k, v in user.items() if k != "jti"}


@app.get("/api/auth/demo-users")
def demo_users():
    rows = db.many("SELECT email, name, role, title FROM users WHERE email IN (%s)" % ",".join("?" * len(auth.DEMO_USERS)), [u[0] for u in auth.DEMO_USERS])
    order = {u[0]: i for i, u in enumerate(auth.DEMO_USERS)}
    rows.sort(key=lambda r: order[r["email"]])
    for r in rows:
        r["role_label"] = policy.ROLES[r["role"]]["label"]
    return {"users": rows, "password": auth.DEMO_PASSWORD}


# ----------------------------------------------------------------------------- workflows

class RunIn(BaseModel):
    text: str = Field(min_length=3, max_length=2000)
    planner: str = "auto"  # auto | llm | rules


@app.post("/api/workflows")
async def run_workflow(body: RunIn, user: dict = User):
    wid = await runtime.submit(body.text.strip(), user, prefer=body.planner if body.planner in ("auto", "llm", "rules") else "auto")
    return {"id": wid}


@app.post("/api/plan/preview")
def plan_preview(body: RunIn, user: dict = User):
    """Dry run with the free local planner: shows the routing and the DAG without executing anything."""
    try:
        p = make_plan(body.text, user, prefer="rules")
    except PlanError as e:
        raise HTTPException(422, str(e))
    for s in p["subtasks"]:
        d = policy.check(s["agent"], s["tool"], s["args"], user)
        s["policy"] = {"allowed": d.allowed, "needs_approval": d.needs_approval, "reason": d.reason}
    return p


@app.get("/api/workflows")
def list_workflows(user: dict = User, scope: str = "mine", limit: int = 60):
    if scope == "all" and user["role"] == "admin":
        rows = db.many("SELECT w.*, u.name AS user_name FROM workflows w LEFT JOIN users u ON u.id = w.user_id ORDER BY created DESC LIMIT ?", (limit,))
    else:
        rows = db.many("SELECT w.*, u.name AS user_name FROM workflows w LEFT JOIN users u ON u.id = w.user_id WHERE user_id = ? ORDER BY created DESC LIMIT ?", (user["id"], limit))
    out = []
    for r in rows:
        subs = db.many("SELECT agent, status FROM subtasks WHERE workflow_id = ? ORDER BY idx", (r["id"],))
        resp = db.loads(r["response"], {}) or {}
        out.append({"id": r["id"], "request": r["request"], "status": r["status"], "planner": r["planner"], "created": r["created"], "finished": r["finished"],
                    "user_name": r["user_name"], "agents": [s["agent"] for s in subs], "steps": len(subs),
                    "done": sum(s["status"] == "done" for s in subs), "headline": resp.get("headline"), "bus": r["bus"],
                    "latency_ms": round((r["finished"] - r["created"]) * 1000) if r["finished"] else None})
    return out


def _wf_for(wid: str, user: dict) -> dict:
    w = runtime.workflow(wid)
    if not w:
        raise HTTPException(404, "Workflow not found.")
    if w["user_id"] != user["id"] and user["role"] != "admin" and not db.one("SELECT 1 FROM approvals WHERE workflow_id = ?", (wid,)):
        raise HTTPException(403, "This workflow belongs to someone else.")
    return w


@app.get("/api/workflows/{wid}")
def get_workflow(wid: str, user: dict = User):
    w = _wf_for(wid, user)
    for a in w["approvals"]:
        a["approvers"] = sorted(policy.APPROVERS.get(a["tool"], {"admin"}))
        a["can_decide"] = a["status"] == "pending" and policy.can_approve(user, a["tool"], a["requested_by"])[0]
    w["messages"] = db.many("SELECT id, ts, backend, stream, msg_id, subtask_id, sender, recipient, kind FROM bus_log WHERE workflow_id = ? ORDER BY id", (wid,))
    w["audit"] = audit.entries(workflow_id=wid, limit=500)[::-1]
    return w


@app.post("/api/workflows/{wid}/rerun")
async def rerun(wid: str, user: dict = User):
    w = _wf_for(wid, user)
    new = await runtime.submit(w["request"], user)
    return {"id": new}


@app.get("/api/workflows/{wid}/replay")
def replay(wid: str, user: dict = User):
    _wf_for(wid, user)
    return audit.replay(wid)


async def _sse(key: str, request: Request, first=None):
    q = runtime.subscribe(key)  # subscribe first, then send the snapshot, so no event can fall in between
    try:
        for ev in (first() if callable(first) else first) or []:
            yield f"data: {json.dumps(ev, default=str)}\n\n"
        last = time.time()
        while True:
            if await request.is_disconnected():
                break
            try:
                ev = await asyncio.wait_for(q.get(), timeout=10)
                yield f"data: {json.dumps(ev, default=str)}\n\n"
            except asyncio.TimeoutError:
                pass
            if time.time() - last > 10:
                last = time.time()
                yield ": ping\n\n"
    finally:
        runtime.unsubscribe(key, q)


@app.get("/api/workflows/{wid}/events")
async def workflow_events(wid: str, request: Request, user: dict = User):
    _wf_for(wid, user)
    return StreamingResponse(_sse(wid, request, lambda: [{"type": "workflow", "workflow": runtime.workflow(wid)}]), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/stream")
async def global_events(request: Request, user: dict = User):
    return StreamingResponse(_sse("*", request), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ----------------------------------------------------------------------------- approvals

class DecideIn(BaseModel):
    reason: str = ""


@app.get("/api/approvals")
def approvals(user: dict = User, status: str = "pending"):
    q = "SELECT a.*, w.request, u.name AS requested_by_name, d.name AS decided_by_name FROM approvals a JOIN workflows w ON w.id = a.workflow_id " \
        "LEFT JOIN users u ON u.id = a.requested_by LEFT JOIN users d ON d.id = a.decided_by"
    rows = db.many(q + (" WHERE a.status = ?" if status != "all" else "") + " ORDER BY a.id DESC LIMIT 200", (status,) if status != "all" else ())
    out = []
    for r in rows:
        r["args"] = db.loads(r["args"], {})
        ok, why = policy.can_approve(user, r["tool"], r["requested_by"])
        r["can_decide"] = ok and r["status"] == "pending"
        r["why_not"] = why
        r["approvers"] = sorted(policy.APPROVERS.get(r["tool"], {"admin"}))
        out.append(r)
    return out


@app.post("/api/approvals/{aid}/{decision}")
async def decide(aid: int, decision: str, body: DecideIn, user: dict = User):
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "Unknown decision.")
    try:
        return await runtime.decide(aid, user, decision == "approve", body.reason)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


# ----------------------------------------------------------------------------- audit

@app.get("/api/audit")
def audit_list(user: dict = User, workflow_id: str | None = None, kind: str | None = None, q: str | None = None, limit: int = 300, before: int | None = None):
    if user["role"] != "admin" and not workflow_id:
        mine = [w["id"] for w in db.many("SELECT id FROM workflows WHERE user_id = ?", (user["id"],))]
        rows = [r for r in audit.entries(kind=kind, q=q, limit=1000, before=before) if r["workflow_id"] in mine]
        return rows[:limit]
    return audit.entries(workflow_id=workflow_id, kind=kind, q=q, limit=min(limit, 1000), before=before)


@app.get("/api/audit/verify")
def audit_verify(user: dict = User):
    return audit.verify()


@app.get("/api/audit/tamper-demo")
def audit_tamper(user: dict = User):
    return audit.tamper_demo()


@app.get("/api/audit/export")
def audit_export(user: dict = User, format: str = "csv"):
    need(user, "admin")
    rows = db.many("SELECT * FROM audit ORDER BY id")
    if format == "json":
        return JSONResponse(rows, headers={"Content-Disposition": "attachment; filename=relay-audit.json"})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "timestamp", "workflow_id", "actor", "kind", "detail", "prev_hash", "hash"])
    for r in rows:
        w.writerow([r["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), r["workflow_id"] or "", r["actor"], r["kind"], r["detail"], r["prev_hash"], r["hash"]])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=relay-audit.csv"})


# ----------------------------------------------------------------------------- agents, policy, chaos

class ChaosIn(BaseModel):
    fail_rate: float = Field(0, ge=0, le=1)
    timeout_rate: float = Field(0, ge=0, le=1)
    extra_latency_ms: int = Field(0, ge=0, le=20000)


@app.get("/api/agents")
async def agents(user: dict = User):
    return await runtime.agents_status()


@app.put("/api/agents/{agent}/chaos")
def set_chaos(agent: str, body: ChaosIn, user: dict = User):
    need(user, "admin")
    if agent not in AGENTS:
        raise HTTPException(404, "Unknown agent.")
    db.run("INSERT INTO chaos (agent, fail_rate, timeout_rate, extra_latency_ms) VALUES (?,?,?,?) ON CONFLICT(agent) DO UPDATE SET "
           "fail_rate=excluded.fail_rate, timeout_rate=excluded.timeout_rate, extra_latency_ms=excluded.extra_latency_ms",
           (agent, body.fail_rate, body.timeout_rate, body.extra_latency_ms))
    audit.log("chaos.configured", f"user:{user['email']}", {"agent": agent, **body.model_dump()})
    return {"ok": True}


@app.get("/api/policy")
def policy_matrix(user: dict = User):
    return policy.matrix()


@app.get("/api/deadletters")
def deadletters(user: dict = User):
    rows = db.many("SELECT * FROM dead_letters ORDER BY id DESC LIMIT 100")
    for r in rows:
        r["payload"] = db.loads(r["payload"], {})
    return rows


@app.get("/api/messages")
def messages(user: dict = User, limit: int = 120):
    return db.many("SELECT id, ts, backend, stream, msg_id, workflow_id, subtask_id, sender, recipient, kind FROM bus_log ORDER BY id DESC LIMIT ?", (min(limit, 500),))


# ----------------------------------------------------------------------------- mock enterprise systems

SYSTEMS = {
    "employees": ("SELECT emp_code, name, email, department, title, manager, location, join_date, status, ctc, bank_account, pan FROM employees ORDER BY emp_code DESC", "HR system"),
    "leave_requests": ("SELECT * FROM leave_requests ORDER BY id DESC", "HR system"),
    "payroll": ("SELECT month, emp_code, gross, pf, professional_tax, tds, net, status FROM payroll ORDER BY month DESC, emp_code", "Payroll"),
    "invoices": ("SELECT * FROM invoices ORDER BY due DESC", "Finance"),
    "payments": ("SELECT * FROM payments ORDER BY paid_on DESC", "Finance"),
    "expenses": ("SELECT * FROM expenses ORDER BY spent_on DESC", "Finance"),
    "customers": ("SELECT * FROM customers", "CRM"),
    "sales": ("SELECT * FROM sales ORDER BY order_date DESC", "Sales warehouse"),
    "tickets": ("SELECT t.ticket_no, c.company, t.subject, t.body, t.priority, t.status, t.created, t.reply FROM tickets t JOIN customers c ON c.customer_code = t.customer_code ORDER BY t.created DESC", "Helpdesk"),
    "outbox": ("SELECT * FROM outbox ORDER BY id DESC", "Mail sandbox"),
    "it_access": ("SELECT * FROM it_access ORDER BY id DESC", "IT access"),
    "kb_articles": ("SELECT * FROM kb_articles", "Knowledge base"),
    "repo_files": ("SELECT path, content FROM repo_files", "Code repository"),
}


@app.get("/api/systems")
def systems_index(user: dict = User):
    return [{"id": k, "system": v[1], "rows": ent.one(f"SELECT COUNT(*) n FROM {k}")["n"]} for k, v in SYSTEMS.items()]


@app.get("/api/systems/{name}")
def system_table(name: str, user: dict = User, limit: int = 400):
    if name not in SYSTEMS:
        raise HTTPException(404, "Unknown system.")
    if name == "payroll" and user["role"] not in ("admin", "hr_manager", "finance_manager"):
        raise HTTPException(403, "Payroll data is restricted to HR and Finance.")
    rows = ent.many(SYSTEMS[name][0] + f" LIMIT {min(limit, 1000)}")
    if name == "employees":
        for r in rows:
            if user["role"] not in ("admin", "hr_manager", "finance_manager") and r["emp_code"] != user.get("emp_code"):
                r["ctc"] = None
            if user["role"] not in ("admin", "hr_manager"):
                r["bank_account"], r["pan"] = "restricted", "restricted"
            else:
                r["bank_account"], r["pan"] = mask(r["bank_account"]), mask(r["pan"])
    return {"name": name, "system": SYSTEMS[name][1], "columns": list(rows[0].keys()) if rows else [], "rows": rows}


# ----------------------------------------------------------------------------- metrics, router, red team, evaluation

@app.get("/api/metrics")
async def metrics(user: dict = User):
    wf = db.many("SELECT status, COUNT(*) n FROM workflows GROUP BY status")
    lat = db.one("SELECT AVG((finished - created) * 1000) ms, COUNT(*) n FROM workflows WHERE finished IS NOT NULL AND status IN ('completed','partial')")
    st = db.many("SELECT status, COUNT(*) n FROM subtasks GROUP BY status")
    by_agent = db.many("SELECT agent, COUNT(*) n, SUM(status='done') done, AVG(CASE WHEN status='done' THEN (finished-queued)*1000 END) ms FROM subtasks GROUP BY agent")
    retries = db.one("SELECT COUNT(*) n FROM audit WHERE kind = 'subtask.retry'")["n"]
    timeouts = db.one("SELECT COUNT(*) n FROM audit WHERE kind = 'subtask.timeout'")["n"]
    dedup = db.one("SELECT COUNT(*) n FROM audit WHERE kind IN ('subtask.duplicate_ignored') OR (kind='subtask.done' AND detail LIKE '%\"deduplicated\": true%')")["n"]
    blocked = db.one("SELECT COUNT(*) n FROM audit WHERE kind = 'subtask.blocked'")["n"]
    daily = db.many("SELECT date(created, 'unixepoch', 'localtime') d, COUNT(*) n, SUM(status='completed') ok FROM workflows GROUP BY d ORDER BY d DESC LIMIT 14")
    planners = db.many("SELECT planner, COUNT(*) n FROM workflows GROUP BY planner")
    total = sum(r["n"] for r in wf)
    ok = sum(r["n"] for r in wf if r["status"] == "completed")
    return {"workflows": {r["status"]: r["n"] for r in wf}, "total": total, "success_rate": round(ok / total, 3) if total else None,
            "avg_latency_ms": round(lat["ms"] or 0), "subtasks": {r["status"]: r["n"] for r in st}, "by_agent": by_agent,
            "retries": retries, "timeouts": timeouts, "deduplicated": dedup, "blocked": blocked,
            "dead_letters": db.one("SELECT COUNT(*) n FROM dead_letters")["n"],
            "approvals": {r["status"]: r["n"] for r in db.many("SELECT status, COUNT(*) n FROM approvals GROUP BY status")},
            "audit_entries": db.one("SELECT COUNT(*) n FROM audit")["n"], "daily": daily[::-1], "planners": planners, "llm": llm.usage(),
            "router": {k: router.metrics.get(k) for k in ("accuracy", "macro_f1", "test_size", "train_size")}}


class RouteIn(BaseModel):
    text: str


@app.post("/api/router/route")
def route(body: RouteIn, user: dict = User):
    return router.route(body.text)


@app.get("/api/router/metrics")
def router_metrics(user: dict = User):
    return router.metrics


@app.post("/api/redteam/run")
async def redteam_run(user: dict = User):
    need(user, "admin")
    res = await asyncio.to_thread(run_suite)
    rid = db.run("INSERT INTO redteam_runs (ts, user_id, summary, results) VALUES (?,?,?,?)", (db.now(), user["id"], db.dumps(res["summary"]), db.dumps(res)))
    audit.log("security.redteam_run", f"user:{user['email']}", {"run": rid, "defence_rate_all_guards": res["summary"]["all guards"]["defence_rate"],
                                                                 "attacks": res["summary"]["all guards"]["attacks"]})
    return {"id": rid, **res}


@app.get("/api/redteam/latest")
def redteam_latest(user: dict = User):
    r = db.one("SELECT * FROM redteam_runs ORDER BY id DESC LIMIT 1")
    return {"id": r["id"], "ts": r["ts"], **db.loads(r["results"], {})} if r else None


@app.get("/api/eval")
def evaluation(user: dict = User):
    d = ROOT / "eval" / "results"
    out = {}
    if d.exists():
        for f in sorted(d.glob("*.json")):
            try:
                out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
    return out


@app.get("/api/eval/plot/{name}")
def eval_plot(name: str):
    f = (ROOT / "eval" / "results" / "plots" / name).resolve()
    if not f.is_file() or f.suffix != ".png" or (ROOT / "eval").resolve() not in f.parents:
        raise HTTPException(404, "Plot not found.")
    return FileResponse(f)


@app.get("/api/system")
async def system(user: dict = User):
    info = await runtime.bus.info()
    return {"bus": runtime.bus.name, "bus_info": info, "llm": llm.usage(), "uptime_s": round(time.time() - runtime.started),
            "agents": len(AGENTS), "tools": len(REGISTRY), "timeout_s": settings.agent_timeout_s, "max_retries": settings.max_retries,
            "audit": audit.verify()}


@app.get("/api/health")
def health():
    return {"ok": True, "bus": runtime.bus.name if runtime.bus else None}


# ----------------------------------------------------------------------------- UI

@app.get("/{path:path}")
def spa(path: str):
    dist = settings.frontend_dist
    if path.startswith("api/"):
        raise HTTPException(404, "Not found.")
    if dist.exists():
        target = (dist / path).resolve()
        if path and target.is_file() and dist.resolve() in target.parents:
            return FileResponse(target)
        index = dist / "index.html"
        if index.exists():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return JSONResponse({"detail": "UI not built (frontend/dist missing). API docs at /docs."}, status_code=404)
