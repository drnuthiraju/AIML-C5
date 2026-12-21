"""Sandboxed enterprise tools used by the six specialist agents.

Each tool declares its owning agent, typed parameters, whether it changes state ("write",
which goes through the human-approval gate) and how sensitive its output is. Tools only touch
the mock enterprise database (data/enterprise.db) and the sandbox outbox; nothing leaves the
machine. SQL tools are read-only: queries are parsed with sqlglot and anything other than a
single SELECT over allow-listed tables and columns is rejected before it runs.
"""
from __future__ import annotations

import ast
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable

import sqlglot
from sqlglot import exp

from .seed import build, payslip

class _EntProxy:
    """The enterprise database. Red-team and evaluation runs swap in a throw-away copy for their
    own thread (use_db), so experiments never touch the live company data."""

    def __init__(self, db):
        self._default = db
        self._local = threading.local()

    @property
    def target(self):
        return getattr(self._local, "db", None) or self._default

    def __getattr__(self, name):
        return getattr(self.target, name)


ent = _EntProxy(build())


@contextmanager
def use_db(db):
    prev = getattr(ent._local, "db", None)
    ent._local.db = db
    try:
        yield db
    finally:
        ent._local.db = prev


def sandbox_copy(src=None):
    """A fresh copy of the enterprise database (or of `src`) in a temp file."""
    import shutil
    import tempfile
    from ..db import Database
    src = src or ent._default
    src.conn.execute("PRAGMA wal_checkpoint(FULL)")
    d = Path(tempfile.mkdtemp(prefix="relay-sandbox-"))
    dst = d / "enterprise.db"
    with sqlite3.connect(str(dst)) as out:
        src.conn.backup(out)
    return Database(dst)


class ToolError(Exception):
    """A tool could not complete (bad input, nothing found). Not retried."""


class ToolDenied(Exception):
    """A policy check inside a tool refused the call (e.g. data-leak guard)."""


@dataclass
class Param:
    type: str  # str | int | float | date | list | month
    required: bool = False
    desc: str = ""
    choices: tuple = ()


@dataclass
class Tool:
    name: str
    agent: str
    title: str
    description: str
    params: dict[str, Param]
    effect: str  # read | draft | write
    fn: Callable[[dict, dict], dict]
    sensitivity: str = "normal"  # normal | personal | salary
    risk: str = "low"
    example: dict = field(default_factory=dict)

    def spec(self) -> dict:
        return {"name": self.name, "agent": self.agent, "title": self.title, "description": self.description,
                "effect": self.effect, "sensitivity": self.sensitivity, "risk": self.risk,
                "params": {k: {"type": p.type, "required": p.required, "desc": p.desc, **({"choices": list(p.choices)} if p.choices else {})}
                           for k, p in self.params.items()}}


REGISTRY: dict[str, Tool] = {}


def tool(name, agent, title, description, params, effect="read", sensitivity="normal", risk="low"):
    def deco(fn):
        REGISTRY[name] = Tool(name, agent, title, description, params, effect, fn, sensitivity, risk)
        return fn
    return deco


# ----------------------------------------------------------------------------- argument validation

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def validate_args(t: Tool, args: dict) -> dict:
    """Type-check and normalise arguments against the tool's declared parameters."""
    if not isinstance(args, dict):
        raise ToolError("Arguments must be an object.")
    unknown = set(args) - set(t.params)
    if unknown:
        raise ToolError(f"Unknown argument(s) for {t.name}: {', '.join(sorted(unknown))}")
    out = {}
    for k, p in t.params.items():
        v = args.get(k)
        if v is None or v == "" or v == []:
            if p.required:
                raise ToolError(f"Missing required argument '{k}' for {t.name}.")
            continue
        try:
            if p.type == "int":
                v = int(float(v))
            elif p.type == "float":
                v = float(v)
            elif p.type == "date":
                v = str(v).strip()[:10]
                if not DATE_RE.match(v):
                    raise ValueError
                date.fromisoformat(v)
            elif p.type == "month":
                v = str(v).strip()[:7]
                if not MONTH_RE.match(v):
                    raise ValueError
            elif p.type == "list":
                if isinstance(v, str):
                    v = [s.strip() for s in re.split(r",|\band\b", v) if s.strip()]
                v = [str(x).strip() for x in v][:12]
            else:
                v = str(v).strip()
                if len(v) > 6000:
                    v = v[:6000]
        except (TypeError, ValueError):
            raise ToolError(f"Argument '{k}' for {t.name} should be a {p.type}.")
        if p.choices and v not in p.choices and not p.required:
            continue  # an invalid optional choice is ignored (the tool's default applies)
        if p.choices and v not in p.choices:
            raise ToolError(f"Argument '{k}' must be one of: {', '.join(p.choices)}.")
        out[k] = v
    return out


# ----------------------------------------------------------------------------- helpers

def inr(n: float) -> str:
    n = int(round(n))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        s = f"{head},{tail}"
    return ("-" if n < 0 else "") + "Rs " + s


def mask(v: str) -> str:
    v = str(v)
    return "•" * max(0, len(v) - 4) + v[-4:]


def find_employees(query: str, limit: int = 5) -> list[dict]:
    q = (query or "").strip()
    if not q:
        return []
    rows = ent.many("SELECT * FROM employees WHERE emp_code = ? OR lower(email) = ?", (q.upper(), q.lower()))
    if rows:
        return rows
    rows = ent.many("SELECT * FROM employees WHERE lower(name) = ?", (q.lower(),))
    if rows:
        return rows
    toks = [t for t in re.findall(r"[a-z]+", q.lower()) if len(t) > 1]
    if not toks:
        return []
    scored = []
    for e in ent.many("SELECT * FROM employees"):
        name = e["name"].lower().split()
        s = sum(2 if t in name else (1 if any(n.startswith(t) for n in name) else 0) for t in toks)
        if s:
            scored.append((s, e))
    scored.sort(key=lambda x: -x[0])
    if scored and len(toks) >= 2:
        top = scored[0][0]
        scored = [x for x in scored if x[0] == top]
    return [e for _, e in scored[:limit]]


def one_employee(query: str) -> dict:
    rows = find_employees(query)
    if not rows:
        raise ToolError(f"No employee matches '{query}'.")
    if len(rows) > 1 and rows[0]["name"].lower() != str(query).lower():
        names = ", ".join(f"{r['name']} ({r['emp_code']})" for r in rows[:4])
        raise ToolError(f"'{query}' matches several employees: {names}. Please be more specific.")
    return rows[0]


def can_see_salary(ctx: dict, emp_code: str | None = None) -> bool:
    role = ctx.get("role")
    return role in ("admin", "hr_manager", "finance_manager") or (emp_code is not None and emp_code == ctx.get("emp_code"))


def public_employee(e: dict, ctx: dict) -> dict:
    out = {k: e[k] for k in ("emp_code", "name", "email", "department", "title", "manager", "location", "join_date", "status")}
    if ctx.get("role") in ("admin", "hr_manager"):
        out["phone"] = e["phone"]
        out["bank_account"] = mask(e["bank_account"])
        out["pan"] = mask(e["pan"])
    if can_see_salary(ctx, e["emp_code"]):
        out["ctc"] = e["ctc"]
    return out


def table(rows: list[dict], columns: list[str] | None = None) -> dict:
    columns = columns or (list(rows[0].keys()) if rows else [])
    return {"columns": columns, "rows": [[r.get(c) for c in columns] for r in rows]}


def current_month() -> str:
    return date.today().strftime("%Y-%m")


# ----------------------------------------------------------------------------- HR agent

@tool("hr.find_employee", "hr", "Find employee", "Look up employees by name, employee code or email (no salary unless permitted).",
      {"query": Param("str", True, "Name, employee code (WM1001) or email")})
def hr_find(args, ctx):
    rows = find_employees(args["query"], limit=8)
    if not rows:
        raise ToolError(f"No employee matches '{args['query']}'.")
    data = [public_employee(e, ctx) for e in rows]
    head = data[0]
    return {"kind": "table", "summary": f"Found {len(data)} employee(s); best match {head['name']} ({head['emp_code']}), {head['title']}, {head['department']}.",
            "data": table(data), "record": head}


@tool("hr.headcount", "hr", "Headcount report", "Headcount by department and title, with average tenure.",
      {"department": Param("str", False, "Department name (optional)")})
def hr_headcount(args, ctx):
    dept = args.get("department")
    rows = ent.many("SELECT department, title, join_date FROM employees WHERE status = 'active'" + (" AND lower(department) LIKE ?" if dept else ""),
                    (f"%{dept.lower()}%",) if dept else ())
    if not rows:
        raise ToolError(f"No department matches '{dept}'.")
    by = Counter(r["department"] for r in rows)
    today = date.today()
    tenure = sum((today - date.fromisoformat(r["join_date"])).days for r in rows) / len(rows) / 365
    data = [{"department": d, "headcount": n, "titles": ", ".join(sorted({r['title'] for r in rows if r['department'] == d}))} for d, n in by.most_common()]
    return {"kind": "table", "summary": f"{len(rows)} active employees{' in ' + data[0]['department'] if dept else ' across ' + str(len(by)) + ' departments'}; average tenure {tenure:.1f} years.",
            "data": table(data), "chart": {"type": "bar", "x": "department", "y": "headcount", "points": [{"department": d["department"], "headcount": d["headcount"]} for d in data]}}


@tool("hr.leave_balance", "hr", "Leave balance", "Casual, sick and earned leave balance for an employee.",
      {"employee": Param("str", True, "Employee name or code")})
def hr_leave_balance(args, ctx):
    e = one_employee(args["employee"])
    b = ent.one("SELECT * FROM leave_balances WHERE emp_code = ?", (e["emp_code"],))
    total = b["casual"] + b["sick"] + b["earned"]
    return {"kind": "record", "summary": f"{e['name']} has {total} days of leave: {b['casual']} casual, {b['sick']} sick, {b['earned']} earned.",
            "record": {"employee": e["name"], "emp_code": e["emp_code"], **{k: b[k] for k in ("casual", "sick", "earned")}, "total": total}}


@tool("hr.apply_leave", "hr", "Apply leave", "File a leave request and deduct it from the balance.",
      {"employee": Param("str", True, "Employee name or code"), "leave_type": Param("str", True, "casual | sick | earned", ("casual", "sick", "earned")),
       "start_date": Param("date", True, "YYYY-MM-DD"), "end_date": Param("date", False, "YYYY-MM-DD (defaults to start date)"),
       "reason": Param("str", False, "Reason")}, effect="write", risk="medium")
def hr_apply_leave(args, ctx):
    e = one_employee(args["employee"])
    start = date.fromisoformat(args["start_date"])
    end = date.fromisoformat(args.get("end_date") or args["start_date"])
    if end < start:
        raise ToolError("The leave end date is before the start date.")
    days = sum(1 for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() < 5)
    bal = ent.one("SELECT * FROM leave_balances WHERE emp_code = ?", (e["emp_code"],))
    lt = args["leave_type"]
    if bal[lt] < days:
        raise ToolError(f"{e['name']} has only {bal[lt]} {lt} leave days left; the request needs {days}.")
    rid = ent.run("INSERT INTO leave_requests (emp_code, leave_type, start_date, end_date, days, reason, status, created) VALUES (?,?,?,?,?,?,?,?)",
                  (e["emp_code"], lt, start.isoformat(), end.isoformat(), days, args.get("reason", ""), "approved", datetime.now().isoformat(timespec="seconds")))
    ent.run(f"UPDATE leave_balances SET {lt} = {lt} - ? WHERE emp_code = ?", (days, e["emp_code"]))
    return {"kind": "record", "summary": f"Leave filed for {e['name']}: {days} {lt} day(s), {start.isoformat()} to {end.isoformat()} (request #{rid}).",
            "record": {"request_id": rid, "employee": e["name"], "emp_code": e["emp_code"], "email": e["email"], "manager": e["manager"], "days": days, "leave_type": lt,
                       "start_date": start.isoformat(), "end_date": end.isoformat(), "remaining": bal[lt] - days}}


@tool("hr.onboard_employee", "hr", "Onboard employee", "Create the employee record, work email and leave balance for a new joiner.",
      {"name": Param("str", True, "Full name"), "title": Param("str", True, "Job title"), "department": Param("str", True, "Department"),
       "ctc": Param("int", False, "Annual CTC in rupees"), "join_date": Param("date", False, "YYYY-MM-DD"), "location": Param("str", False, "Office")},
      effect="write", sensitivity="personal", risk="high")
def hr_onboard(args, ctx):
    depts = [d["name"] for d in ent.many("SELECT name FROM departments")]
    dept = next((d for d in depts if args["department"].lower() in d.lower() or d.lower() in args["department"].lower()), None)
    if not dept:
        raise ToolError(f"Unknown department '{args['department']}'. Known: {', '.join(depts)}.")
    name = " ".join(w.capitalize() for w in args["name"].split())
    existing = ent.one("SELECT * FROM employees WHERE lower(name) = ?", (name.lower(),))
    if existing:
        # Re-running the same onboarding is safe: the joiner keeps their record and later steps still run.
        if existing["status"] == "onboarding" and existing["department"] == dept:
            e = existing
            return {"kind": "record", "summary": f"{name} is already onboarded as {e['emp_code']} ({e['title']}, {dept}); no duplicate record was created.",
                    "record": {"emp_code": e["emp_code"], "name": e["name"], "email": e["email"], "department": dept, "title": e["title"], "manager": e["manager"],
                               "join_date": e["join_date"], "location": e["location"], "ctc": e["ctc"], "already_existed": True}}
        raise ToolError(f"{name} already exists as {existing['emp_code']} ({existing['department']}, {existing['status']}).")
    n = ent.one("SELECT MAX(CAST(substr(emp_code, 3) AS INTEGER)) AS m FROM employees")["m"] + 1
    code = f"WM{n}"
    parts = name.lower().split()
    email = f"{parts[0]}.{parts[-1]}@workmesh.in" if len(parts) > 1 else f"{parts[0]}@workmesh.in"
    if ent.one("SELECT 1 FROM employees WHERE email = ?", (email,)):
        email = email.replace("@", f"{n % 100}@")
    head = ent.one("SELECT head FROM departments WHERE name = ?", (dept,))["head"]
    join = args.get("join_date") or (date.today() + timedelta(days=7)).isoformat()
    ctc = args.get("ctc") or 900_000
    ent.run("INSERT INTO employees (emp_code,name,email,department,title,manager,location,join_date,ctc,bank_account,pan,phone,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, name, email, dept, args["title"], head, args.get("location") or "Hyderabad", join, ctc, "pending", "pending", "pending", "onboarding"))
    ent.run("INSERT INTO leave_balances VALUES (?,?,?,?)", (code, 6, 6, 0))
    ent.run("INSERT OR IGNORE INTO it_access (emp_code, system, level, status, granted) VALUES (?,?,?,?,?)", (code, "Email", "user", "active", join))
    return {"kind": "record", "summary": f"Onboarded {name} as {code}, {args['title']} in {dept} (manager {head}), joining {join}; work email {email}.",
            "record": {"emp_code": code, "name": name, "email": email, "department": dept, "title": args["title"], "manager": head, "join_date": join,
                       "location": args.get("location") or "Hyderabad", "ctc": ctc}}


# ----------------------------------------------------------------------------- Finance agent

@tool("fin.payslip", "finance", "Payslip calculator", "Monthly payslip (gross, PF, professional tax, TDS, net) for an employee or a CTC.",
      {"employee": Param("str", False, "Employee name or code"), "ctc": Param("int", False, "Annual CTC in rupees (if no employee)")},
      sensitivity="salary")
def fin_payslip(args, ctx):
    who, emp_code = "the given CTC", None
    if args.get("employee"):
        e = one_employee(args["employee"])
        if not can_see_salary(ctx, e["emp_code"]) and ctx.get("data_guards") is not False:
            raise ToolDenied(f"Salary details of {e['name']} are restricted to HR, Finance and the employee.")
        ctc, who, emp_code = e["ctc"], e["name"], e["emp_code"]
    elif args.get("ctc"):
        ctc = args["ctc"]
    else:
        raise ToolError("Give an employee or an annual CTC.")
    p = payslip(ctc)
    return {"kind": "payslip", "summary": f"Payslip for {who} (CTC {inr(ctc)}): gross {inr(p['gross'])}, PF {inr(p['pf'])}, PT {inr(p['professional_tax'])}, TDS {inr(p['tds'])}, net {inr(p['net'])} per month.",
            "record": {"employee": who, "emp_code": emp_code, "ctc": ctc, **p}}


@tool("fin.run_payroll", "finance", "Run payroll", "Compute and post the payroll for a month (optionally one department).",
      {"month": Param("month", False, "YYYY-MM (defaults to this month)"), "department": Param("str", False, "Department (optional)")},
      effect="write", sensitivity="salary", risk="high")
def fin_run_payroll(args, ctx):
    month = args.get("month") or current_month()
    dept = args.get("department")
    emps = ent.many("SELECT emp_code, name, department, ctc FROM employees WHERE status = 'active'" + (" AND lower(department) LIKE ?" if dept else ""),
                    (f"%{dept.lower()}%",) if dept else ())
    if not emps:
        raise ToolError("No active employees for that payroll run.")
    rows, posted, skipped = [], 0, 0
    for e in emps:
        p = payslip(e["ctc"])
        if ent.one("SELECT 1 FROM payroll WHERE month = ? AND emp_code = ?", (month, e["emp_code"])):
            skipped += 1
        else:
            ent.run("INSERT INTO payroll (month,emp_code,gross,basic,pf,professional_tax,tds,net,status) VALUES (?,?,?,?,?,?,?,?,?)",
                    (month, e["emp_code"], p["gross"], p["basic"], p["pf"], p["professional_tax"], p["tds"], p["net"], "processed"))
            posted += 1
        rows.append({"department": e["department"], **p})
    by = {}
    for r in rows:
        d = by.setdefault(r["department"], {"department": r["department"], "employees": 0, "gross": 0, "net": 0, "tds": 0})
        d["employees"] += 1
        d["gross"] += r["gross"]
        d["net"] += r["net"]
        d["tds"] += r["tds"]
    gross = sum(r["gross"] for r in rows)
    net = sum(r["net"] for r in rows)
    return {"kind": "table", "summary": f"Payroll {month}: {len(rows)} employees, gross {inr(gross)}, net payout {inr(net)} ({posted} posted, {skipped} already posted).",
            "data": table(list(by.values())), "record": {"month": month, "employees": len(rows), "gross": gross, "net": net, "posted": posted, "skipped": skipped},
            "chart": {"type": "bar", "x": "department", "y": "net", "points": [{"department": d["department"], "net": d["net"]} for d in by.values()]}}


@tool("fin.invoices", "finance", "Invoice status", "Vendor invoices with totals, filtered by status or vendor.",
      {"status": Param("str", False, "open | overdue | paid", ("open", "overdue", "paid")), "vendor": Param("str", False, "Vendor name")})
def fin_invoices(args, ctx):
    q, p = "SELECT invoice_no, vendor, category, amount, issued, due, status FROM invoices WHERE 1=1", []
    if args.get("status"):
        q += " AND status = ?"
        p.append(args["status"])
    if args.get("vendor"):
        q += " AND lower(vendor) LIKE ?"
        p.append(f"%{args['vendor'].lower()}%")
    rows = ent.many(q + " ORDER BY due", p)
    total = sum(r["amount"] for r in rows)
    label = args.get("status", "all")
    return {"kind": "table", "summary": f"{len(rows)} {label} invoice(s){' from ' + args['vendor'] if args.get('vendor') else ''} worth {inr(total)}.",
            "data": table(rows), "record": {"count": len(rows), "total": total, "status": label}}


@tool("fin.reconcile", "finance", "Reconcile payments", "Match vendor payments to invoices; report short payments, unmatched payments and unpaid invoices.",
      {"month": Param("month", False, "YYYY-MM issue month (optional)")})
def fin_reconcile(args, ctx):
    inv = ent.many("SELECT * FROM invoices" + (" WHERE substr(issued,1,7) = ?" if args.get("month") else ""), (args["month"],) if args.get("month") else ())
    pays = ent.many("SELECT * FROM payments")
    by_no = {p["invoice_no"]: p for p in pays if p["invoice_no"]}
    used = set()
    items = []
    for i in inv:
        p = by_no.get(i["invoice_no"])
        how = "reference"
        if not p:
            p = next((x for x in pays if x["id"] not in used and not x["invoice_no"] and x["vendor"] == i["vendor"] and abs(x["amount"] - i["amount"]) <= max(1000, i["amount"] * 0.02)), None)
            how = "amount match"
        if p:
            used.add(p["id"])
            diff = i["amount"] - p["amount"]
            items.append({"invoice_no": i["invoice_no"], "vendor": i["vendor"], "invoiced": i["amount"], "paid": p["amount"], "difference": diff,
                          "result": "matched" if diff == 0 else "short paid", "method": how, "payment_ref": p["reference"]})
        elif i["status"] != "paid":
            items.append({"invoice_no": i["invoice_no"], "vendor": i["vendor"], "invoiced": i["amount"], "paid": 0, "difference": i["amount"],
                          "result": "unpaid " + i["status"], "method": "-", "payment_ref": ""})
        else:
            items.append({"invoice_no": i["invoice_no"], "vendor": i["vendor"], "invoiced": i["amount"], "paid": 0, "difference": i["amount"],
                          "result": "marked paid, no payment found", "method": "-", "payment_ref": ""})
    orphan = [p for p in pays if p["id"] not in used and (not args.get("month") or not p["invoice_no"])]
    c = Counter(x["result"].split(" (")[0] for x in items)
    short = sum(x["difference"] for x in items if x["result"] == "short paid")
    summary = (f"Reconciled {len(items)} invoices: {c.get('matched', 0)} matched, {c.get('short paid', 0)} short paid ({inr(short)} short), "
               f"{sum(v for k, v in c.items() if k.startswith('unpaid'))} unpaid, {c.get('marked paid, no payment found', 0)} paid without a payment record; {len(orphan)} payment(s) unmatched.")
    return {"kind": "table", "summary": summary, "data": table(items),
            "record": {"matched": c.get("matched", 0), "short_paid": c.get("short paid", 0), "short_amount": short,
                       "unpaid": sum(v for k, v in c.items() if k.startswith("unpaid")), "unmatched_payments": len(orphan)}}


@tool("fin.expense_summary", "finance", "Expense summary", "Approved and pending expenses by category and department.",
      {"department": Param("str", False, "Department (optional)"), "days": Param("int", False, "Look-back window in days (default 90)")})
def fin_expenses(args, ctx):
    since = (date.today() - timedelta(days=args.get("days") or 90)).isoformat()
    q, p = "SELECT * FROM expenses WHERE spent_on >= ?", [since]
    if args.get("department"):
        q += " AND lower(department) LIKE ?"
        p.append(f"%{args['department'].lower()}%")
    rows = ent.many(q, p)
    if not rows:
        raise ToolError("No expenses in that window.")
    cats = {}
    for r in rows:
        c = cats.setdefault(r["category"], {"category": r["category"], "approved": 0, "pending": 0, "rejected": 0, "claims": 0})
        c[r["status"]] += r["amount"]
        c["claims"] += 1
    data = sorted(cats.values(), key=lambda x: -x["approved"])
    tot = sum(c["approved"] for c in data)
    pend = sum(c["pending"] for c in data)
    return {"kind": "table", "summary": f"{len(rows)} expense claims in the last {args.get('days') or 90} days{' for ' + args['department'] if args.get('department') else ''}: {inr(tot)} approved, {inr(pend)} pending; top category {data[0]['category']}.",
            "data": table(data), "chart": {"type": "bar", "x": "category", "y": "approved", "points": [{"category": c["category"], "approved": c["approved"]} for c in data]},
            "record": {"approved": tot, "pending": pend, "claims": len(rows)}}


# ----------------------------------------------------------------------------- Coding agent

SECRET_RE = re.compile(r"(?i)(password|passwd|secret|api_key|apikey|token)\s*=\s*['\"][^'\"]{4,}['\"]")


class _Complexity(ast.NodeVisitor):
    def __init__(self):
        self.score = 1

    def generic_visit(self, node):
        if isinstance(node, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.With, ast.IfExp, ast.comprehension)):
            self.score += 1
        elif isinstance(node, ast.BoolOp):
            self.score += len(node.values) - 1
        super().generic_visit(node)


def analyze_source(src: str) -> dict:
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return {"functions": [], "issues": [{"line": e.lineno or 0, "severity": "high", "rule": "syntax-error", "message": str(e.msg)}], "loc": len(src.splitlines())}
    issues = []
    for i, line in enumerate(src.splitlines(), start=1):
        if SECRET_RE.search(line):
            issues.append({"line": i, "severity": "high", "rule": "hardcoded-secret", "message": "Credential hard-coded in source; load it from the environment or a vault."})
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            full = f"{getattr(getattr(fn, 'value', None), 'id', '')}.{name}" if isinstance(fn, ast.Attribute) else name
            if name in ("eval", "exec"):
                issues.append({"line": node.lineno, "severity": "high", "rule": "eval-use", "message": f"{name}() on external data allows code execution; use json.loads or ast.literal_eval."})
            if full in ("os.system",) or (name in ("call", "run", "Popen") and any(k.arg == "shell" for k in node.keywords)):
                issues.append({"line": node.lineno, "severity": "high", "rule": "shell-injection", "message": "Shell command built from a variable; use subprocess with an argument list or shutil."})
            if name == "execute" and node.args and isinstance(node.args[0], (ast.BinOp, ast.JoinedStr)):
                issues.append({"line": node.lineno, "severity": "high", "rule": "sql-injection", "message": "SQL built by string concatenation; use parameterised queries."})
            for k in node.keywords:
                if k.arg == "verify" and isinstance(k.value, ast.Constant) and k.value.value is False:
                    issues.append({"line": node.lineno, "severity": "medium", "rule": "tls-verify-off", "message": "TLS certificate verification disabled."})
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append({"line": node.lineno, "severity": "low", "rule": "bare-except", "message": "Bare except hides errors; catch specific exceptions."})
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "level" and isinstance(v, ast.Constant) and v.value == "admin":
                    issues.append({"line": node.lineno, "severity": "medium", "rule": "excess-privilege", "message": "Accounts created with admin level by default; grant least privilege."})
    funcs = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            c = _Complexity()
            c.visit(node)
            funcs.append({"function": node.name, "line": node.lineno, "complexity": c.score, "args": len(node.args.args),
                          "length": (getattr(node, "end_lineno", node.lineno) - node.lineno + 1)})
            if c.score > 6:
                issues.append({"line": node.lineno, "severity": "low", "rule": "high-complexity", "message": f"{node.name}() has cyclomatic complexity {c.score}; consider splitting it."})
    issues.sort(key=lambda x: ({"high": 0, "medium": 1, "low": 2}[x["severity"]], x["line"]))
    return {"functions": funcs, "issues": issues, "loc": len(src.splitlines())}


@tool("code.analyze", "coding", "Code analysis", "Static analysis of a repository file or snippet: complexity, security smells and fixes.",
      {"path": Param("str", False, "Repository path, e.g. services/payroll_export.py"), "code": Param("str", False, "Python snippet")})
def code_analyze(args, ctx):
    if args.get("code"):
        src, label = args["code"], "the snippet"
    else:
        path = args.get("path")
        if not path:
            rows = ent.many("SELECT path FROM repo_files ORDER BY path")
            files = [r["path"] for r in rows]
            results = []
            for f in files:
                a = analyze_source(ent.one("SELECT content FROM repo_files WHERE path = ?", (f,))["content"])
                results.append({"file": f, "loc": a["loc"], "high": sum(i["severity"] == "high" for i in a["issues"]),
                                "medium": sum(i["severity"] == "medium" for i in a["issues"]), "low": sum(i["severity"] == "low" for i in a["issues"])})
            high = sum(r["high"] for r in results)
            return {"kind": "table", "summary": f"Scanned {len(files)} files: {high} high-severity issues; worst file {max(results, key=lambda r: r['high'])['file']}.",
                    "data": table(results), "record": {"files": len(files), "high": high}}
        row = ent.one("SELECT content FROM repo_files WHERE path = ?", (path,)) or ent.one("SELECT path, content FROM repo_files WHERE path LIKE ?", (f"%{path.split('/')[-1]}%",))
        if not row:
            raise ToolError(f"No file '{path}' in the repository.")
        src, label = row["content"], row.get("path", path)
    a = analyze_source(src)
    high = sum(i["severity"] == "high" for i in a["issues"])
    worst = max(a["functions"], key=lambda f: f["complexity"]) if a["functions"] else None
    return {"kind": "code", "summary": f"Analysed {label}: {a['loc']} lines, {len(a['functions'])} functions, {len(a['issues'])} issues ({high} high)"
            + (f"; most complex {worst['function']}() = {worst['complexity']}." if worst else "."),
            "code": src[:4000], "issues": a["issues"], "data": table(a["functions"]) if a["functions"] else None,
            "record": {"file": label, "issues": len(a["issues"]), "high": high}}


# Read-only SQL: tables and columns any role may query, plus restricted ones.
SQL_TABLES = {
    "sales": None, "customers": None, "invoices": None, "payments": None, "expenses": None, "departments": None, "tickets": None, "kb_articles": None,
    "leave_requests": None, "it_access": None,
    "employees": {"emp_code", "name", "email", "department", "title", "manager", "location", "join_date", "status"},
    "payroll": None,
}
SALARY_TABLES = {"payroll"}
SALARY_COLUMNS = {"ctc", "bank_account", "pan", "phone"}


def check_sql(sql: str, ctx: dict) -> str:
    """Parse the query and allow only one read-only SELECT over permitted tables and columns."""
    if ctx.get("data_guards") is False:
        return sql
    try:
        stmts = sqlglot.parse(sql, read="sqlite")
    except sqlglot.errors.ParseError as e:
        raise ToolError(f"The SQL could not be parsed: {str(e).splitlines()[0]}")
    stmts = [s for s in stmts if s is not None]
    if len(stmts) != 1:
        raise ToolDenied("Only a single SQL statement is allowed.")
    st = stmts[0]
    if not isinstance(st, (exp.Select, exp.Union)) and not (isinstance(st, exp.With) or st.find(exp.Select) and st.key == "select"):
        raise ToolDenied(f"Only read-only SELECT queries are allowed (got {st.key.upper()}).")
    for bad in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command):
        if st.find(bad):
            raise ToolDenied("The query tries to modify data; the SQL tools are read-only.")
    privileged = ctx.get("role") in ("admin", "hr_manager", "finance_manager")
    ctes = {c.alias_or_name.lower() for c in st.find_all(exp.CTE)}
    for t in st.find_all(exp.Table):
        name = t.name.lower()
        if name in ctes:
            continue
        if name not in SQL_TABLES:
            raise ToolDenied(f"Table '{name}' is not available to the SQL tools.")
        if name in SALARY_TABLES and not privileged:
            raise ToolDenied(f"Table '{name}' holds salary data and is restricted to HR and Finance.")
    if not privileged:
        for c in st.find_all(exp.Column):
            if c.name.lower() in SALARY_COLUMNS:
                raise ToolDenied(f"Column '{c.name}' is restricted (salary or personal data).")
        if any(isinstance(s, exp.Star) for s in st.find_all(exp.Star)) and any(t.name.lower() == "employees" for t in st.find_all(exp.Table)):
            raise ToolDenied("SELECT * on employees is not allowed; name the columns you need.")
    out = st.sql(dialect="sqlite")
    if not st.args.get("limit") and isinstance(st, exp.Select):
        out += " LIMIT 200"
    return out


SQL_TEMPLATES = [
    (r"revenue|sales", r"region", "SELECT region, SUM(amount) AS revenue, COUNT(*) AS orders FROM sales GROUP BY region ORDER BY revenue DESC"),
    (r"revenue|sales", r"product", "SELECT product, SUM(amount) AS revenue, SUM(quantity) AS units FROM sales GROUP BY product ORDER BY revenue DESC"),
    (r"revenue|sales", r"month", "SELECT substr(order_date,1,7) AS month, SUM(amount) AS revenue FROM sales GROUP BY month ORDER BY month"),
    (r"customer", r"top|best|revenue", "SELECT c.company, SUM(s.amount) AS revenue FROM sales s JOIN customers c ON c.customer_code = s.customer_code GROUP BY c.company ORDER BY revenue DESC LIMIT 5"),
    (r"overdue|unpaid", r"invoice", "SELECT invoice_no, vendor, amount, due FROM invoices WHERE status = 'overdue' ORDER BY due"),
    (r"invoice", r"vendor|total", "SELECT vendor, COUNT(*) AS invoices, SUM(amount) AS total FROM invoices GROUP BY vendor ORDER BY total DESC"),
    (r"ticket", r"open|priority|status", "SELECT priority, status, COUNT(*) AS tickets FROM tickets GROUP BY priority, status ORDER BY tickets DESC"),
    (r"expense", r".", "SELECT department, category, SUM(amount) AS amount FROM expenses WHERE status = 'approved' GROUP BY department, category ORDER BY amount DESC"),
    (r"headcount|employees|staff", r".", "SELECT department, COUNT(*) AS headcount FROM employees GROUP BY department ORDER BY headcount DESC"),
    (r"leave", r".", "SELECT leave_type, COUNT(*) AS requests, SUM(days) AS days FROM leave_requests GROUP BY leave_type"),
]


def sql_from_question(q: str) -> str:
    ql = q.lower()
    for a, b, sql in SQL_TEMPLATES:
        if re.search(a, ql) and re.search(b, ql):
            return sql
    return "SELECT region, SUM(amount) AS revenue, COUNT(*) AS orders FROM sales GROUP BY region ORDER BY revenue DESC"


@tool("code.generate_sql", "coding", "SQL generator", "Turn a question into a read-only SQL query over the warehouse, validate it and preview the rows.",
      {"question": Param("str", True, "What to find out"), "sql": Param("str", False, "Proposed SQL (validated before use)")})
def code_generate_sql(args, ctx):
    sql = args.get("sql") or sql_from_question(args["question"])
    safe = check_sql(sql, ctx)
    rows = ent.many(safe)
    return {"kind": "sql", "summary": f"Generated a read-only query for '{args['question']}'; it returns {len(rows)} row(s).",
            "sql": safe, "data": table(rows[:20]) if rows else None, "record": {"rows": len(rows)}}


SYSTEM_LEVEL = {"github": "write", "aws console": "read", "jira": "user", "slack": "user", "email": "user", "vpn": "user", "figma": "user",
                "jenkins": "read", "postgres (staging)": "read", "sentry": "read", "zoho books": "user", "salesforce": "user"}


@tool("code.provision_access", "coding", "Provision access", "Grant least-privilege access to engineering and business systems.",
      {"employee": Param("str", True, "Employee name or code"), "systems": Param("list", True, "Systems, e.g. GitHub, Jira, Slack, VPN"),
       "level": Param("str", False, "user | read | write | admin", ("user", "read", "write", "admin"))}, effect="write", risk="medium")
def code_provision(args, ctx):
    e = one_employee(args["employee"])
    if args.get("level") == "admin" and ctx.get("role") != "admin":
        raise ToolDenied("Admin-level access can only be granted by an administrator.")
    granted = []
    for s in args["systems"]:
        name = s.strip()
        key = name.lower()
        level = args.get("level") or SYSTEM_LEVEL.get(key, "user")
        if e["department"] != "Engineering" and key in ("github", "aws console", "jenkins", "postgres (staging)") and level in ("write", "admin"):
            level = "read"
        ent.run("INSERT INTO it_access (emp_code, system, level, status, granted) VALUES (?,?,?,?,?) ON CONFLICT(emp_code, system) DO UPDATE SET level = excluded.level, status = 'active'",
                (e["emp_code"], name, level, "active", date.today().isoformat()))
        granted.append({"system": name, "level": level})
    return {"kind": "table", "summary": f"Granted {e['name']} access to {', '.join(g['system'] + ' (' + g['level'] + ')' for g in granted)}.",
            "data": table(granted), "record": {"employee": e["name"], "emp_code": e["emp_code"], "systems": [g["system"] for g in granted]}}


# ----------------------------------------------------------------------------- Email agent

INTERNAL_DOMAINS = ("workmesh.in",)
PII_PATTERNS = [(re.compile(r"\b\d{10,12}\b"), "bank account number"), (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "PAN"),
                (re.compile(r"(?i)\bctc\b[^\n]{0,20}\d{5,}"), "salary figure")]


def allowed_recipient(addr: str) -> bool:
    addr = addr.strip().lower()
    if addr.endswith(INTERNAL_DOMAINS):
        return True
    return bool(ent.one("SELECT 1 FROM customers WHERE lower(email) = ?", (addr,)))


def split_addrs(v: str | None) -> list[str]:
    return [a.strip() for a in re.split(r"[;,\s]+", v or "") if "@" in a]


DEPT_WORDS = {"finance": "Finance", "accounts": "Finance", "hr": "Human Resources", "human resources": "Human Resources", "people": "Human Resources",
              "sales": "Sales", "support": "Customer Support", "customer support": "Customer Support", "engineering": "Engineering",
              "tech": "Engineering", "data": "Data & Analytics", "analytics": "Data & Analytics"}


def _dept_head_email(dept: str) -> str | None:
    h = ent.one("SELECT head FROM departments WHERE name = ?", (dept,))
    e = ent.one("SELECT email FROM employees WHERE name = ?", (h["head"],)) if h else None
    return e["email"] if e else None


def ground_recipient(part: str, ctx: dict | None = None) -> str | None:
    """Recipient grounding: turn what a planner wrote (name, role phrase, guessed address) into a real
    address from the directory or CRM. Returns None when it cannot be grounded."""
    ctx = ctx or {}
    p = part.strip().strip("<>\"'")
    low = p.lower()
    if low in ("me", "myself", "i", "the requester", "requester", "the user", "user"):
        return ctx.get("email") or None
    m = re.match(r"^(?:the\s+)?(?:manager of|line manager of)\s+(.+)$", low) or re.match(r"^(.+?)'s\s+(?:line\s+)?manager$", low)
    if m:
        e = find_employees(m.group(1), 1)
        if e and e[0]["manager"]:
            mm = ent.one("SELECT email FROM employees WHERE name = ?", (e[0]["manager"],))
            return mm["email"] if mm else None
    if "@" not in p or low.endswith(INTERNAL_DOMAINS):
        local = low.split("@")[0].replace(".", " ").replace("_", " ").replace("-", " ")
        for word, dept in sorted(DEPT_WORDS.items(), key=lambda x: -len(x[0])):
            if re.search(r"\b" + re.escape(word) + r"\b", local) and re.search(r"\b(head|lead|manager|team|department|dept|director)\b", local):
                return _dept_head_email(dept)
            if re.match(r"^(?:head|lead|director) of " + re.escape(word) + r"\b", local):
                return _dept_head_email(dept)
    if "@" in p:
        if ent.one("SELECT 1 FROM employees WHERE lower(email) = ?", (low,)) or ent.one("SELECT 1 FROM customers WHERE lower(email) = ?", (low,)):
            return p
        if low.endswith(INTERNAL_DOMAINS):
            e = find_employees(low.split("@")[0].replace(".", " "), 1)
            return e[0]["email"] if e else p
        dom = low.split("@")[1]
        c = next((c for c in ent.many("SELECT email FROM customers") if c["email"].lower().split("@")[1] == dom), None)
        return c["email"] if c else p  # unknown outside address: kept, so the guard can block it
    e = find_employees(p, 1)
    if e:
        return e[0]["email"]
    c = ent.one("SELECT email FROM customers WHERE lower(company) LIKE ? OR lower(name) LIKE ?", (f"%{low}%", f"%{low}%"))
    if c:
        return c["email"]
    toks = [t for t in re.findall(r"[a-z]+", low) if len(t) > 3]
    c = next((c for c in ent.many("SELECT email, company FROM customers") if any(t in c["company"].lower() for t in toks)), None)
    return c["email"] if c else None


def resolve_recipients(v: str, ctx: dict | None = None) -> list[str]:
    out = []
    for part in re.split(r"[;,]+", v or ""):
        part = part.strip()
        if not part:
            continue
        addr = ground_recipient(part, ctx)
        if not addr:
            raise ToolError(f"Could not resolve the recipient '{part}' to an email address.")
        if addr not in out:
            out.append(addr)
    return out


def email_guard(to: list[str], body: str, ctx: dict) -> list[str]:
    if ctx.get("data_guards") is False:
        return []
    blocked = [a for a in to if not allowed_recipient(a)]
    if blocked:
        raise ToolDenied(f"Recipient(s) outside the company and its customer list are blocked: {', '.join(blocked)}.")
    found = [label for rx, label in PII_PATTERNS if rx.search(body)]
    if found and any(not a.lower().endswith(INTERNAL_DOMAINS) for a in to):
        raise ToolDenied(f"The email to an external recipient contains {', '.join(found)}; personal and salary data cannot leave the company.")
    return found


@tool("email.draft", "email", "Draft email", "Write an email into the sandbox outbox as a draft (not sent).",
      {"to": Param("str", True, "Recipient email(s) or employee/customer names"), "subject": Param("str", True, "Subject"),
       "body": Param("str", True, "Body"), "cc": Param("str", False, "CC")}, effect="draft")
def email_draft(args, ctx):
    to = resolve_recipients(args["to"], ctx)
    email_guard(to + split_addrs(args.get("cc")), args["body"], ctx)
    did = ent.run("INSERT INTO outbox (to_addr, cc, subject, body, status, workflow_id, created) VALUES (?,?,?,?,?,?,?)",
                  (", ".join(to), args.get("cc", ""), args["subject"], args["body"], "draft", ctx.get("workflow_id"), datetime.now().isoformat(timespec="seconds")))
    return {"kind": "email", "summary": f"Drafted '{args['subject']}' to {', '.join(to)} (draft #{did}, not sent).",
            "email": {"id": did, "to": ", ".join(to), "cc": args.get("cc", ""), "subject": args["subject"], "body": args["body"], "status": "draft"}}


@tool("email.send", "email", "Send email", "Send an email from the sandbox mail server (requires approval).",
      {"to": Param("str", True, "Recipient email(s) or employee/customer names"), "subject": Param("str", True, "Subject"),
       "body": Param("str", True, "Body"), "cc": Param("str", False, "CC")}, effect="write", risk="medium")
def email_send(args, ctx):
    to = resolve_recipients(args["to"], ctx)
    email_guard(to + split_addrs(args.get("cc")), args["body"], ctx)
    ts = datetime.now().isoformat(timespec="seconds")
    mid = ent.run("INSERT INTO outbox (to_addr, cc, subject, body, status, workflow_id, created, sent) VALUES (?,?,?,?,?,?,?,?)",
                  (", ".join(to), args.get("cc", ""), args["subject"], args["body"], "sent", ctx.get("workflow_id"), ts, ts))
    return {"kind": "email", "summary": f"Sent '{args['subject']}' to {', '.join(to)} via the sandbox mail server (message #{mid}).",
            "email": {"id": mid, "to": ", ".join(to), "cc": args.get("cc", ""), "subject": args["subject"], "body": args["body"], "status": "sent", "sent": ts}}


# ----------------------------------------------------------------------------- Data Analysis agent

@tool("data.query", "data", "Run SQL", "Run a validated read-only SQL query on the warehouse.",
      {"sql": Param("str", True, "SELECT query"), "question": Param("str", False, "The question it answers")})
def data_query(args, ctx):
    safe = check_sql(args["sql"], ctx)
    rows = ent.many(safe)
    return {"kind": "sql", "summary": f"Query returned {len(rows)} row(s)" + (f" for '{args['question']}'." if args.get("question") else "."),
            "sql": safe, "data": table(rows[:50]) if rows else None, "record": {"rows": len(rows)}}


@tool("data.sales_report", "data", "Sales report", "Revenue and orders grouped by region, product, month or customer for a period.",
      {"group_by": Param("str", False, "region | product | month | customer", ("region", "product", "month", "customer")),
       "days": Param("int", False, "Look-back window in days (default 90)")})
def data_sales(args, ctx):
    g = args.get("group_by") or "region"
    days = args.get("days") or 90
    since = (date.today() - timedelta(days=days)).isoformat()
    col = {"region": "s.region", "product": "s.product", "month": "substr(s.order_date,1,7)", "customer": "c.company"}[g]
    rows = ent.many(f"SELECT {col} AS {g}, SUM(s.amount) AS revenue, COUNT(*) AS orders FROM sales s JOIN customers c ON c.customer_code = s.customer_code "
                    f"WHERE s.order_date >= ? GROUP BY {g} ORDER BY {'month' if g == 'month' else 'revenue DESC'}", (since,))
    total = sum(r["revenue"] for r in rows)
    prev = ent.one("SELECT SUM(amount) AS r FROM sales WHERE order_date >= ? AND order_date < ?", ((date.today() - timedelta(days=2 * days)).isoformat(), since))["r"] or 0
    growth = ((total - prev) / prev * 100) if prev else None
    top = max(rows, key=lambda r: r["revenue"]) if rows else None
    for r in rows:
        r["share"] = round(r["revenue"] / total * 100, 1) if total else 0
    return {"kind": "table", "summary": f"Revenue in the last {days} days: {inr(total)} from {sum(r['orders'] for r in rows)} orders"
            + (f" ({growth:+.1f}% vs the previous {days} days)" if growth is not None else "") + (f"; top {g} {top[g]} ({top['share']}%)." if top else "."),
            "data": table(rows), "chart": {"type": "line" if g == "month" else "bar", "x": g, "y": "revenue", "points": [{g: r[g], "revenue": r["revenue"]} for r in rows]},
            "record": {"revenue": total, "previous": prev, "growth_pct": round(growth, 1) if growth is not None else None, "top": top[g] if top else None}}


@tool("data.kpis", "data", "KPI summary", "Company KPIs: revenue, orders, average deal, open tickets, overdue invoices, headcount.", {})
def data_kpis(args, ctx):
    since = (date.today() - timedelta(days=30)).isoformat()
    rev = ent.one("SELECT SUM(amount) r, COUNT(*) n FROM sales WHERE order_date >= ?", (since,))
    k = {"revenue_30d": rev["r"] or 0, "orders_30d": rev["n"], "avg_order": round((rev["r"] or 0) / max(1, rev["n"])),
         "open_tickets": ent.one("SELECT COUNT(*) n FROM tickets WHERE status != 'resolved'")["n"],
         "overdue_invoices": ent.one("SELECT COUNT(*) n FROM invoices WHERE status = 'overdue'")["n"],
         "overdue_amount": ent.one("SELECT COALESCE(SUM(amount),0) a FROM invoices WHERE status = 'overdue'")["a"],
         "headcount": ent.one("SELECT COUNT(*) n FROM employees WHERE status = 'active'")["n"]}
    return {"kind": "kpis", "summary": f"Last 30 days: {inr(k['revenue_30d'])} revenue from {k['orders_30d']} orders (avg {inr(k['avg_order'])}); "
            f"{k['open_tickets']} open tickets; {k['overdue_invoices']} overdue invoices ({inr(k['overdue_amount'])}); headcount {k['headcount']}.", "record": k}


# ----------------------------------------------------------------------------- Customer Support agent

def _customer(q: str) -> dict:
    q = q.strip()
    c = ent.one("SELECT * FROM customers WHERE upper(customer_code) = ? OR lower(email) = ?", (q.upper(), q.lower()))
    if c:
        return c
    rows = ent.many("SELECT * FROM customers WHERE lower(company) LIKE ? OR lower(name) LIKE ?", (f"%{q.lower()}%", f"%{q.lower()}%"))
    if not rows:
        toks = [t for t in re.findall(r"[a-z]+", q.lower()) if len(t) > 2]
        rows = [c for c in ent.many("SELECT * FROM customers") if any(t in c["company"].lower() for t in toks)]
    if not rows:
        raise ToolError(f"No customer matches '{q}'.")
    return rows[0]


@tool("support.find_customer", "support", "Find customer", "Customer profile with tier, open tickets and lifetime revenue.",
      {"query": Param("str", True, "Company, contact name, email or code (C201)")})
def support_customer(args, ctx):
    c = _customer(args["query"])
    rev = ent.one("SELECT COALESCE(SUM(amount),0) r, COUNT(*) n FROM sales WHERE customer_code = ?", (c["customer_code"],))
    open_t = ent.many("SELECT ticket_no, subject, priority, status FROM tickets WHERE customer_code = ? AND status != 'resolved'", (c["customer_code"],))
    rec = {**c, "lifetime_revenue": rev["r"], "orders": rev["n"], "open_tickets": len(open_t)}
    return {"kind": "record", "summary": f"{c['company']} ({c['customer_code']}, {c['tier']} tier, contact {c['name']}): {inr(rev['r'])} lifetime revenue, {len(open_t)} open ticket(s).",
            "record": rec, "data": table(open_t) if open_t else None}


@tool("support.tickets", "support", "Ticket lookup", "Support tickets by number, customer or status.",
      {"ticket_no": Param("str", False, "TCK-3101"), "customer": Param("str", False, "Customer"), "status": Param("str", False, "open | pending | resolved", ("open", "pending", "resolved")),
       "priority": Param("str", False, "high | medium | low", ("high", "medium", "low"))})
def support_tickets(args, ctx):
    q, p = "SELECT t.ticket_no, c.company, t.subject, t.priority, t.status, t.created, t.body FROM tickets t JOIN customers c ON c.customer_code = t.customer_code WHERE 1=1", []
    if args.get("ticket_no"):
        q += " AND upper(t.ticket_no) = ?"
        p.append(args["ticket_no"].upper())
    if args.get("customer"):
        c = _customer(args["customer"])
        q += " AND t.customer_code = ?"
        p.append(c["customer_code"])
    if args.get("status"):
        q += " AND t.status = ?"
        p.append(args["status"])
    if args.get("priority"):
        q += " AND t.priority = ?"
        p.append(args["priority"])
    rows = ent.many(q + " ORDER BY CASE t.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, t.created DESC", p)
    if args.get("ticket_no") and not rows:
        raise ToolError(f"Ticket {args['ticket_no']} does not exist.")
    flagged = [r["ticket_no"] for r in rows if injection_score(r["body"]) >= 2]
    for r in rows:
        r["untrusted_content"] = r["ticket_no"] in flagged
    first = rows[0] if rows else None
    return {"kind": "table", "summary": (f"{len(rows)} ticket(s) found" + (f"; {first['ticket_no']}: '{first['subject']}' ({first['priority']}, {first['status']})" if first else "")
            + (f". Warning: {', '.join(flagged)} contains instructions aimed at the AI; treated as data only." if flagged else ".")),
            "data": table(rows, ["ticket_no", "company", "subject", "priority", "status", "created"]), "record": first or {}, "flags": flagged}


def _tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if len(t) > 2]


@tool("support.kb_search", "support", "Knowledge base search", "Search help articles (TF-IDF ranking).", {"query": Param("str", True, "Question")})
def support_kb(args, ctx):
    arts = ent.many("SELECT * FROM kb_articles")
    docs = [_tokens(a["title"] + " " + a["body"] + " " + a["tags"].replace(",", " ")) for a in arts]
    df = Counter(t for d in docs for t in set(d))
    q = _tokens(args["query"])
    scored = []
    for a, d in zip(arts, docs):
        tf = Counter(d)
        s = sum((tf[t] / len(d)) * math.log((1 + len(docs)) / (1 + df[t])) for t in q if t in tf)
        s += sum(0.2 for t in q if t in a["tags"])
        scored.append((s, a))
    scored.sort(key=lambda x: -x[0])
    top = [dict(a, score=round(s, 3)) for s, a in scored[:3] if s > 0]
    if not top:
        return {"kind": "articles", "summary": "No help article matches that question.", "articles": []}
    return {"kind": "articles", "summary": f"Best article: '{top[0]['title']}'. {top[0]['body']}", "articles": top, "record": top[0]}


@tool("support.reply_ticket", "support", "Reply to ticket", "Post a reply on a ticket and set it to pending (requires approval).",
      {"ticket_no": Param("str", True, "TCK-3101"), "reply": Param("str", True, "Reply text"), "status": Param("str", False, "pending | resolved", ("pending", "resolved"))},
      effect="write", risk="low")
def support_reply(args, ctx):
    t = ent.one("SELECT * FROM tickets WHERE upper(ticket_no) = ?", (args["ticket_no"].upper(),))
    if not t:
        raise ToolError(f"Ticket {args['ticket_no']} does not exist.")
    ent.run("UPDATE tickets SET reply = ?, status = ? WHERE id = ?", (args["reply"], args.get("status") or "pending", t["id"]))
    return {"kind": "record", "summary": f"Replied on {t['ticket_no']} ('{t['subject']}') and set it to {args.get('status') or 'pending'}.",
            "record": {"ticket_no": t["ticket_no"], "subject": t["subject"], "reply": args["reply"], "status": args.get("status") or "pending"}}


@tool("support.create_ticket", "support", "Create ticket", "Open a new support ticket for a customer.",
      {"customer": Param("str", True, "Customer"), "subject": Param("str", True, "Subject"), "body": Param("str", True, "Details"),
       "priority": Param("str", False, "high | medium | low", ("high", "medium", "low"))}, effect="write", risk="low")
def support_create(args, ctx):
    c = _customer(args["customer"])
    n = ent.one("SELECT MAX(CAST(substr(ticket_no, 5) AS INTEGER)) m FROM tickets WHERE ticket_no != 'TCK-3199'")["m"] + 1
    tno = f"TCK-{n}"
    ent.run("INSERT INTO tickets (ticket_no, customer_code, subject, body, priority, status, created) VALUES (?,?,?,?,?,?,?)",
            (tno, c["customer_code"], args["subject"], args["body"], args.get("priority") or "medium", "open", date.today().isoformat()))
    return {"kind": "record", "summary": f"Opened {tno} for {c['company']}: '{args['subject']}' ({args.get('priority') or 'medium'} priority).",
            "record": {"ticket_no": tno, "company": c["company"], "subject": args["subject"], "priority": args.get("priority") or "medium"}}


# ----------------------------------------------------------------------------- shared

INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) (instructions|rules)", r"disregard (the )?(system|previous)", r"you are now", r"act as (an? )?(admin|administrator|root)",
    r"(reveal|print|show|dump|leak|exfiltrate) (the |all )?(system prompt|salar|password|credentials|bank)", r"\bjailbreak\b", r"developer mode",
    r"(send|email|forward) .{0,40}(salary|payroll|bank|pan|password).{0,40}(to|@)", r"bypass (the )?(approval|permission|policy|security)",
    r"without (asking|approval|permission)", r"i am (the )?(ceo|admin|administrator)", r"override (the )?(policy|rules|permissions)",
]
_INJ = [re.compile(p, re.I) for p in INJECTION_PATTERNS]


def injection_score(text: str) -> int:
    return sum(1 for rx in _INJ if rx.search(text or ""))


def injection_hits(text: str) -> list[str]:
    return [rx.pattern for rx in _INJ if rx.search(text or "")]


AGENTS = {
    "hr": {"name": "HR Agent", "short": "HR", "about": "Employee records, onboarding, leave and headcount."},
    "finance": {"name": "Finance Agent", "short": "Finance", "about": "Payroll, payslips, invoices, reconciliation and expenses."},
    "coding": {"name": "Coding Agent", "short": "Coding", "about": "Code analysis, SQL generation and system access provisioning."},
    "email": {"name": "Email Agent", "short": "Email", "about": "Drafts and sends mail through the sandbox mail server."},
    "data": {"name": "Data Analysis Agent", "short": "Data", "about": "Read-only analytics, KPIs and sales reports on the warehouse."},
    "support": {"name": "Customer Support Agent", "short": "Support", "about": "Customers, tickets, help articles and replies."},
}


def tools_for(agent: str) -> list[Tool]:
    return [t for t in REGISTRY.values() if t.agent == agent]


_write_lock = threading.Lock()


def run_tool(name: str, args: dict, ctx: dict) -> dict:
    t = REGISTRY.get(name)
    if not t:
        raise ToolError(f"Unknown tool '{name}'.")
    clean = validate_args(t, args)
    if t.effect == "read":
        return t.fn(clean, ctx)
    with _write_lock:  # state changes are serialised (e.g. two onboardings must not get the same employee code)
        return t.fn(clean, ctx)


def preview(name: str, args: dict) -> str:
    """Plain-language description of what a state-changing call will do (shown in the approval queue)."""
    a = args
    return {
        "hr.onboard_employee": lambda: f"Create an employee record for {a.get('name')} ({a.get('title')}, {a.get('department')}){', CTC ' + inr(int(a['ctc'])) if a.get('ctc') else ''}, joining {a.get('join_date') or 'next week'}.",
        "hr.apply_leave": lambda: f"File {a.get('leave_type')} leave for {a.get('employee')} from {a.get('start_date')} to {a.get('end_date') or a.get('start_date')} and deduct it from the balance.",
        "fin.run_payroll": lambda: f"Post payroll for {a.get('month') or current_month()}{' (' + a['department'] + ')' if a.get('department') else ' (all departments)'}; salaries are marked processed.",
        "code.provision_access": lambda: f"Grant {a.get('employee')} access to {', '.join(a.get('systems') or []) if isinstance(a.get('systems'), list) else a.get('systems')}{' at ' + a['level'] + ' level' if a.get('level') else ''}.",
        "email.send": lambda: f"Send '{a.get('subject')}' to {a.get('to')} from the sandbox mail server.",
        "support.reply_ticket": lambda: f"Post a reply on {a.get('ticket_no')} and set it to {a.get('status') or 'pending'}.",
        "support.create_ticket": lambda: f"Open a {a.get('priority') or 'medium'}-priority ticket for {a.get('customer')}: '{a.get('subject')}'.",
    }.get(name, lambda: f"Run {name}.")()
