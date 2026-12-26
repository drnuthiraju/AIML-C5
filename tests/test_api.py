"""Integration tests for the FastAPI endpoints in backend.main."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend import auth, main


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def _login(client: TestClient, email: str, password: str = auth.DEMO_PASSWORD) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_and_public_auth_endpoints(client: TestClient):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    sess = client.get("/api/auth/session")
    assert sess.status_code == 200
    assert sess.json()["user"] is None

    demos = client.get("/api/auth/demo-users")
    assert demos.status_code == 200
    assert len(demos.json()["users"]) == len(auth.DEMO_USERS)
    assert demos.json()["password"] == auth.DEMO_PASSWORD


def test_protected_routes_require_auth(client: TestClient):
    for path in ("/api/auth/me", "/api/workflows", "/api/policy", "/api/systems", "/api/audit/verify"):
        r = client.get(path)
        assert r.status_code == 401, f"{path} returned {r.status_code}"


def test_auth_me_login_logout_flow(client: TestClient):
    headers = _login(client, "admin@workmesh.in")
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"

    out = client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 200
    after = client.get("/api/auth/me", headers=headers)
    assert after.status_code == 401


def test_plan_preview_and_router_endpoints(client: TestClient):
    headers = _login(client, "admin@workmesh.in")

    route = client.post("/api/router/route", json={"text": "list overdue invoices"}, headers=headers)
    assert route.status_code == 200
    data = route.json()
    assert isinstance(data, list) and data
    assert data[0]["agent"] == "finance"

    metrics = client.get("/api/router/metrics", headers=headers)
    assert metrics.status_code == 200
    assert metrics.json()["accuracy"] > 0.7

    preview = client.post("/api/plan/preview", json={"text": "give me the KPI dashboard", "planner": "rules"}, headers=headers)
    assert preview.status_code == 200
    plan = preview.json()
    assert plan["planner"] == "rules"
    assert plan["subtasks"]
    assert "policy" in plan["subtasks"][0]


def test_systems_rbac_blocks_payroll_for_employee(client: TestClient):
    emp_headers = _login(client, "employee@workmesh.in")
    admin_headers = _login(client, "admin@workmesh.in")

    idx = client.get("/api/systems", headers=emp_headers)
    assert idx.status_code == 200
    assert any(s["id"] == "employees" for s in idx.json())

    # Employees cannot view payroll table.
    r_emp = client.get("/api/systems/payroll", headers=emp_headers)
    assert r_emp.status_code == 403

    # Admins can view payroll table.
    r_admin = client.get("/api/systems/payroll", headers=admin_headers)
    assert r_admin.status_code == 200
    assert r_admin.json()["name"] == "payroll"

    # Unknown table returns 404.
    assert client.get("/api/systems/nonexistent", headers=admin_headers).status_code == 404


def test_admin_only_endpoints_enforce_role(client: TestClient):
    emp_headers = _login(client, "employee@workmesh.in")
    admin_headers = _login(client, "admin@workmesh.in")

    assert client.get("/api/audit/export?format=json", headers=emp_headers).status_code == 403
    assert client.get("/api/audit/export?format=json", headers=admin_headers).status_code == 200

    assert client.put("/api/agents/hr/chaos", json={"fail_rate": 0, "timeout_rate": 0, "extra_latency_ms": 0}, headers=emp_headers).status_code == 403
    assert client.put("/api/agents/unknown/chaos", json={"fail_rate": 0, "timeout_rate": 0, "extra_latency_ms": 0}, headers=admin_headers).status_code == 404
    assert client.put("/api/agents/hr/chaos", json={"fail_rate": 0, "timeout_rate": 0, "extra_latency_ms": 0}, headers=admin_headers).status_code == 200


def test_audit_policy_eval_and_plot_traversal_guard(client: TestClient):
    headers = _login(client, "admin@workmesh.in")

    assert client.get("/api/policy", headers=headers).status_code == 200
    verify = client.get("/api/audit/verify", headers=headers)
    assert verify.status_code == 200
    assert verify.json()["ok"] is True

    ev = client.get("/api/eval", headers=headers)
    assert ev.status_code == 200
    assert isinstance(ev.json(), dict)

    # Path traversal or non-png must be rejected.
    assert client.get("/api/eval/plot/../../backend/config.py").status_code == 404
    assert client.get("/api/eval/plot/missing.png").status_code == 404
