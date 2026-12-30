"""Entity extraction for the offline rule planner (people, customers, dates, months, money, systems...)."""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

from ..enterprise.tools import ent, SYSTEM_LEVEL

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
WEEKDAYS = {d.lower(): i for i, d in enumerate(calendar.day_name)}
DEPT_ALIASES = {"engineering": "Engineering", "engineers": "Engineering", "tech": "Engineering", "finance": "Finance", "accounts": "Finance",
                "hr": "Human Resources", "human resources": "Human Resources", "people team": "Human Resources", "sales": "Sales",
                "customer support": "Customer Support", "support": "Customer Support", "data & analytics": "Data & Analytics",
                "data and analytics": "Data & Analytics", "analytics": "Data & Analytics", "data": "Data & Analytics"}
TITLES = ["Senior Software Engineer", "Software Engineer", "Tech Lead", "DevOps Engineer", "QA Engineer", "Accountant", "Financial Analyst",
          "Payroll Specialist", "Finance Manager", "HR Executive", "Talent Partner", "HR Manager", "Account Executive", "Sales Manager",
          "Business Development Rep", "Support Associate", "Support Lead", "Customer Success Manager", "Data Analyst", "Data Engineer",
          "Analytics Manager", "Product Manager", "Designer", "Intern"]
TITLE_DEPT = {"Software Engineer": "Engineering", "Senior Software Engineer": "Engineering", "Tech Lead": "Engineering", "DevOps Engineer": "Engineering",
              "QA Engineer": "Engineering", "Accountant": "Finance", "Financial Analyst": "Finance", "Payroll Specialist": "Finance",
              "Finance Manager": "Finance", "HR Executive": "Human Resources", "Talent Partner": "Human Resources", "HR Manager": "Human Resources",
              "Account Executive": "Sales", "Sales Manager": "Sales", "Business Development Rep": "Sales", "Support Associate": "Customer Support",
              "Support Lead": "Customer Support", "Customer Success Manager": "Customer Support", "Data Analyst": "Data & Analytics",
              "Data Engineer": "Data & Analytics", "Analytics Manager": "Data & Analytics", "Product Manager": "Engineering", "Designer": "Engineering",
              "Intern": "Engineering"}
FILES = {"payroll export": "services/payroll_export.py", "invoice matcher": "services/invoice_matcher.py", "tickets api": "api/tickets.py",
         "ticket api": "api/tickets.py", "onboarding job": "jobs/onboarding.py", "onboarding script": "jobs/onboarding.py"}
EXTRA_SYSTEMS = ["github", "jira", "slack", "vpn", "aws console", "aws", "figma", "jenkins", "sentry", "zoho books", "salesforce", "email", "postgres (staging)"]
NAME_STOP = {"as", "in", "for", "with", "to", "and", "the", "a", "an", "on", "from", "joining", "who", "starting", "at", "into"}


def _employees() -> list[dict]:
    return ent.many("SELECT emp_code, name, email, department, title, manager FROM employees")


def find_people(text: str) -> list[dict]:
    t = text.lower()
    emps = _employees()
    found = [e for e in emps if re.search(r"\b" + re.escape(e["name"].lower()) + r"\b", t)]
    taken = {w for e in found for w in e["name"].lower().split()}
    firsts: dict[str, list] = {}
    for e in emps:
        firsts.setdefault(e["name"].split()[0].lower(), []).append(e)
    for tok in re.findall(r"\b[A-Z][a-z]+\b", text):
        lo = tok.lower()
        if lo in taken:
            continue
        if lo in firsts and len(firsts[lo]) == 1 and firsts[lo][0] not in found:
            found.append(firsts[lo][0])
    return found


def find_customer(text: str) -> dict | None:
    t = text.lower()
    m = re.search(r"\bC2\d\d\b", text, re.I)
    for c in ent.many("SELECT customer_code, name, company, email FROM customers"):
        if (m and c["customer_code"].lower() == m.group(0).lower()) or c["company"].lower() in t:
            return c
        first = c["company"].split()[0].lower()
        if len(first) > 4 and re.search(r"\b" + re.escape(first) + r"\b", t):
            return c
    return None


def find_vendor(text: str) -> str | None:
    t = text.lower()
    for v in ("amazon web services", "aws", "microsoft", "airtel", "regus", "zoho", "blue dart", "tata power", "infosys", "swiggy", "dell"):
        if re.search(r"\b" + re.escape(v) + r"\b", t):
            return {"aws": "Amazon Web Services"}.get(v, v.title())
    return None


def find_department(text: str) -> str | None:
    t = text.lower()
    for k in sorted(DEPT_ALIASES, key=len, reverse=True):
        if re.search(r"\b" + re.escape(k) + r"\b", t):
            return DEPT_ALIASES[k]
    return None


def find_title(text: str) -> str | None:
    t = text.lower()
    for ti in TITLES:
        if ti.lower() in t:
            return ti
    m = re.search(r"\bas (?:an? )?([A-Z][a-zA-Z]+(?: [A-Z][a-zA-Z]+){0,2})", text)
    return m.group(1) if m else None


def find_new_hire(text: str) -> str | None:
    m = re.search(r"(?i:onboard|hire|hired|add(?: a)? new (?:employee|joiner|hire)|register(?: new joiner)?|new (?:joiner|hire|employee)|welcome)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})", text)
    if not m:
        m = re.search(r"\b([A-Z][a-z]+\s+[A-Z][a-z]+)\s+(?:joins|is joining|will join|starts)", text)
    if not m:
        return None
    words = [w for w in m.group(1).split() if w.lower() not in NAME_STOP]
    return " ".join(words) if words else None


def find_ctc(text: str) -> int | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:lpa|lakhs?|l\b|lac)", text, re.I)
    if m:
        return int(float(m.group(1)) * 100_000)
    m = re.search(r"(?:ctc|package|salary)[^\d]{0,20}(?:rs\.?|inr|₹)?\s*([\d,]{5,})", text, re.I)
    if m:
        return int(m.group(1).replace(",", ""))
    m = re.search(r"(?:rs\.?|inr|₹)\s*([\d,]{6,})", text, re.I)
    if m:
        return int(m.group(1).replace(",", ""))
    return None


def find_month(text: str, today: date | None = None) -> str | None:
    today = today or date.today()
    t = text.lower()
    m = re.search(r"\b(20\d\d)-(\d\d)\b", t)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    if "last month" in t or "previous month" in t:
        d = today.replace(day=1) - timedelta(days=1)
        return d.strftime("%Y-%m")
    if "this month" in t or "current month" in t:
        return today.strftime("%Y-%m")
    for name, num in MONTHS.items():
        if len(name) >= 3 and re.search(r"\b" + name + r"\b", t) and not re.search(r"\d{1,2}\s*" + name, t):
            y = today.year if num <= today.month else today.year - 1
            return f"{y:04d}-{num:02d}"
    return None


def _day_month(s: str, today: date) -> date | None:
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})", s)
    if m and m.group(2) in MONTHS:
        mon = MONTHS[m.group(2)]
        y = today.year if (mon, int(m.group(1))) >= (today.month, today.day) else today.year + 1
        try:
            return date(y, mon, int(m.group(1)))
        except ValueError:
            return None
    return None


def find_dates(text: str, today: date | None = None) -> tuple[str | None, str | None]:
    today = today or date.today()
    t = text.lower()
    iso = re.findall(r"\b(20\d\d-\d\d-\d\d)\b", t)
    if iso:
        return iso[0], iso[1] if len(iso) > 1 else None
    m = re.search(r"from (\d{1,2})(?:st|nd|rd|th)?\s*(?:to|-|till|until)\s*(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})", t)
    if m and m.group(3) in MONTHS:
        a = _day_month(f"{m.group(1)} {m.group(3)}", today)
        b = _day_month(f"{m.group(2)} {m.group(3)}", today)
        return (a.isoformat() if a else None), (b.isoformat() if b else None)
    m = re.search(r"from (.+?) (?:to|till|until) (.+?)(?:$|[,.;]| and )", t)
    if m:
        a, b = _day_month(m.group(1), today), _day_month(m.group(2), today)
        if a:
            return a.isoformat(), b.isoformat() if b else None
    d = _day_month(t, today)
    if d:
        return d.isoformat(), None
    if "tomorrow" in t:
        return (today + timedelta(days=1)).isoformat(), None
    if "today" in t:
        return today.isoformat(), None
    for name, idx in WEEKDAYS.items():
        if re.search(r"\b(next |this |on )?" + name + r"\b", t):
            delta = (idx - today.weekday()) % 7 or 7
            return (today + timedelta(days=delta)).isoformat(), None
    m = re.search(r"(\d+|two|three|four|five) days? off", t)
    if m:
        n = {"two": 2, "three": 3, "four": 4, "five": 5}.get(m.group(1), None) or int(m.group(1))
        start = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        return start.isoformat(), (start + timedelta(days=n - 1)).isoformat()
    return None, None


def find_systems(text: str) -> list[str]:
    t = text.lower()
    out = []
    for s in sorted(set(list(SYSTEM_LEVEL) + EXTRA_SYSTEMS), key=len, reverse=True):
        if re.search(r"\b" + re.escape(s) + r"\b", t) and not any(s in o.lower() for o in out):
            if s == "email" and not re.search(r"email (account|access|id)", t):
                continue
            out.append({"aws": "AWS Console", "vpn": "VPN", "github": "GitHub", "aws console": "AWS Console", "postgres (staging)": "Postgres (staging)"}.get(s, s.title()))
    return out


def find_file(text: str) -> str | None:
    m = re.search(r"\b([\w\-]+/[\w\-/]+\.py)\b", text)
    if m:
        return m.group(1)
    t = text.lower()
    for k, v in FILES.items():
        if k in t:
            return v
    m = re.search(r"\b(\w+\.py)\b", text)
    return m.group(1) if m else None


def find_days(text: str) -> int | None:
    t = text.lower()
    m = re.search(r"last (\d+) days", t)
    if m:
        return int(m.group(1))
    if "quarter" in t:
        return 90
    if "year" in t:
        return 365
    if "week" in t:
        return 7
    if "month" in t:
        return 30
    return None


def find_group(text: str) -> str | None:
    t = text.lower()
    for g, pat in (("region", r"region"), ("product", r"product"), ("customer", r"customer|client"), ("month", r"month|trend")):
        if re.search(r"\b(by|per|across|each)\s+(?:\w+\s+)?" + pat, t) or re.search(pat + r"[- ]wise", t):
            return g
    if "trend" in t:
        return "month"
    return None


def extract(text: str) -> dict:
    start, end = find_dates(text)
    t = text.lower()
    return {
        "emails": re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text),
        "tickets": [x.upper() for x in re.findall(r"\bTCK-\d{4}\b", text, re.I)],
        "people": find_people(text), "customer": find_customer(text), "vendor": find_vendor(text),
        "department": find_department(text), "title": find_title(text), "new_hire": find_new_hire(text), "ctc": find_ctc(text),
        "month": find_month(text), "start": start, "end": end,
        "leave_type": next((k for k in ("sick", "casual", "earned") if k in t), None),
        "systems": find_systems(text), "file": find_file(text), "days": find_days(text), "group_by": find_group(text),
        "status": next((s for s in ("overdue", "open", "paid", "pending", "resolved") if re.search(r"\b" + s + r"\b", t)), None),
        "priority": next((p for p in ("high", "medium", "low") if re.search(r"\b" + p + r"(?:[- ]priority)?\b", t) and "priority" in t or p == "high" and "urgent" in t), None),
        "self": bool(re.search(r"\b(my|me|i|mine)\b", t)),
    }
