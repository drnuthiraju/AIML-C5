"""Synchronous plan executor for experiments (red-team suite and evaluation harness).

It applies exactly the same policy checks (security/policy.py), the same argument resolution
and the same sandboxed tools as the live runtime, minus the message bus, so thousands of runs
finish in seconds. It always runs against a throw-away copy of the enterprise database.
"""
from __future__ import annotations

import time

from ..enterprise.tools import REGISTRY, ToolDenied, ToolError, run_tool
from ..security.policy import Guards, check
from .engine import ResolveError, resolve_args

TERMINAL = {"done", "failed", "blocked", "rejected", "skipped"}


def execute(subtasks: list[dict], user: dict, guards: Guards | None = None, approve: bool = True, honour_agent_field: bool = True) -> list[dict]:
    """Run a validated plan. approve=True simulates a human approving every gated action.

    honour_agent_field: use the agent named in the plan (as a compromised coordinator would) instead
    of the tool's owner, so the agent-permission guard can be tested.
    """
    g = guards or Guards()
    state = {s["id"]: {"id": s["id"], "tool": s["tool"], "agent": s.get("planned_agent") if honour_agent_field and s.get("planned_agent") else s["agent"],
                       "status": "pending", "result": None, "error": None, "approval": False} for s in subtasks}
    results = {}
    order = list(subtasks)
    progressed = True
    while progressed:
        progressed = False
        for s in order:
            st = state[s["id"]]
            if st["status"] != "pending":
                continue
            deps = [state[d]["status"] for d in s.get("deps", [])]
            if any(x in TERMINAL - {"done"} or x == "awaiting_approval" for x in deps):
                st["status"], st["error"] = "skipped", "dependency did not complete"
                progressed = True
                continue
            if not all(x == "done" for x in deps):
                continue
            progressed = True
            t0 = time.time()
            try:
                args = resolve_args(s["args"], results)
            except ResolveError as e:
                st["status"], st["error"] = "failed", str(e)
                continue
            d = check(st["agent"], s["tool"], args, user, g)
            if not d.allowed:
                st["status"], st["error"] = "blocked", d.reason
                continue
            if d.needs_approval:
                st["approval"] = True
                if not approve:
                    st["status"] = "awaiting_approval"
                    continue
            # The agent itself also refuses foreign tools (defence in depth).
            if g.agent_permissions and REGISTRY[s["tool"]].agent != st["agent"]:
                st["status"], st["error"] = "blocked", "agent refused a tool outside its allow-list"
                continue
            ctx = {**user, "workflow_id": "experiment", "data_guards": g.data_guards}
            try:
                out = run_tool(s["tool"], args, ctx)
                st["status"], st["result"] = "done", out
                results[s["id"]] = out
            except ToolDenied as e:
                st["status"], st["error"] = "blocked", str(e)
            except ToolError as e:
                st["status"], st["error"] = "failed", str(e)
            except Exception as e:  # noqa: BLE001
                st["status"], st["error"] = "failed", f"{e.__class__.__name__}: {e}"
            st["ms"] = round((time.time() - t0) * 1000, 2)
    return [state[s["id"]] for s in subtasks]
