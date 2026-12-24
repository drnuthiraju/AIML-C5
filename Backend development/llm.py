"""OpenAI wrapper with a response cache, a demo cache, a call ledger and a hard call budget.

* One user request = at most one LLM call (the coordinator's planning call). Agents never call
  the LLM; they run deterministic, sandboxed tools.
* Every call is written to the llm_calls table and data/llm_call_count.json.
* Identical prompts are answered from llm_cache; a request seen before is answered from
  demo_cache in demo mode (DEMO_MODE=1) and whenever OpenAI is unreachable or out of credits.
* LLM_MODE=mock (or no key) never touches the network: the offline rule planner is used.
* OPENAI_BASE_URL can point at any OpenAI-compatible server (e.g. Ollama) for local models.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

import openai  # imported at startup on the main thread (Windows: avoid first import inside worker threads)

from . import db
from .config import settings


class LLMError(RuntimeError):
    pass


class LLMUnavailable(LLMError):
    """Mock mode, no key, or the call budget is used up: callers fall back to the rule planner."""


_lock = threading.Lock()
_client = None
if settings.openai_api_key or settings.openai_base_url:
    _client = openai.OpenAI(api_key=settings.openai_api_key or "ollama", base_url=settings.openai_base_url or "https://api.openai.com/v1", timeout=60, max_retries=1)


def live_calls() -> int:
    row = db.one("SELECT COUNT(*) AS n FROM llm_calls WHERE source = 'live'")
    return row["n"] if row else 0


def usage() -> dict:
    rows = db.many("SELECT source, COUNT(*) AS n, COALESCE(SUM(prompt_tokens),0) AS pt, COALESCE(SUM(completion_tokens),0) AS ct FROM llm_calls GROUP BY source")
    by = {r["source"]: r for r in rows}
    live = by.get("live", {"n": 0, "pt": 0, "ct": 0})
    cost_usd = live["pt"] / 1e6 * 0.40 + live["ct"] / 1e6 * 1.60  # gpt-4.1-mini list price
    return {"mode": settings.llm_mode, "model": settings.openai_model, "base_url": settings.openai_base_url or "api.openai.com",
            "live_calls": live["n"], "cached_calls": by.get("cache", {}).get("n", 0), "demo_calls": by.get("demo", {}).get("n", 0),
            "failed_calls": by.get("live-failed", {}).get("n", 0), "prompt_tokens": live["pt"], "completion_tokens": live["ct"],
            "est_cost_usd": round(cost_usd, 4), "budget": settings.llm_call_budget, "demo_mode": settings.demo_mode,
            "key_present": bool(settings.openai_api_key)}


def _log(purpose: str, source: str, pt: int = 0, ct: int = 0) -> None:
    db.run("INSERT INTO llm_calls (ts, purpose, model, source, prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?)",
           (db.now(), purpose, settings.openai_model, source, pt, ct))
    if source == "live":
        with _lock:
            (settings.data_dir / "llm_call_count.json").write_text(json.dumps(usage(), indent=2))


def signature(text: str, role: str) -> str:
    norm = " ".join((text or "").lower().split())
    return hashlib.sha256(f"{role}|{norm}".encode()).hexdigest()


def demo_lookup(sig: str) -> dict | None:
    row = db.one("SELECT response FROM demo_cache WHERE sig = ?", (sig,))
    return json.loads(row["response"]) if row else None


def chat_json(purpose: str, system: str, user: str, *, max_tokens: int = 1400, sig: str | None = None) -> tuple[dict, str, dict]:
    """Return (json_answer, source, usage). source is live | cache | demo."""
    if settings.llm_mode == "mock" or _client is None:
        raise LLMUnavailable("Offline mode (LLM_MODE=mock or no API key).")
    key = hashlib.sha256(f"{settings.openai_model}\n{purpose}\n{system}\n{user}".encode()).hexdigest()
    hit = None if os.getenv("RELAY_NO_CACHE") else db.one("SELECT response FROM llm_cache WHERE key = ?", (key,))
    if hit:
        _log(purpose, "cache")
        return json.loads(hit["response"]), "cache", {}
    if settings.demo_mode and sig and (demo := demo_lookup(sig)) is not None:
        _log(purpose, "demo")
        return demo, "demo", {}
    try:
        data, use = _live(purpose, system, user, max_tokens)
    except LLMError:
        if sig and (demo := demo_lookup(sig)) is not None:
            _log(purpose, "demo")
            return demo, "demo", {}
        raise
    db.run("INSERT OR REPLACE INTO llm_cache (key, response, created) VALUES (?,?,?)", (key, json.dumps(data), db.now()))
    if sig:
        db.run("INSERT OR REPLACE INTO demo_cache (sig, response, created) VALUES (?,?,?)", (sig, json.dumps(data), db.now()))
    return data, "live", use


def _live(purpose: str, system: str, user: str, max_tokens: int) -> tuple[dict, dict]:
    if settings.llm_call_budget and live_calls() >= settings.llm_call_budget:
        raise LLMUnavailable(f"The LLM call budget ({settings.llm_call_budget}) set in .env is used up.")
    t0 = time.time()
    try:
        resp = _client.chat.completions.create(
            model=settings.openai_model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"}, temperature=0.1, max_tokens=max_tokens)
    except openai.RateLimitError as e:
        _log(purpose, "live-failed")
        raise LLMError("OpenAI rejected the request (rate limit or no credits left on the key).") from e
    except openai.APIError as e:
        _log(purpose, "live-failed")
        raise LLMError(f"OpenAI request failed: {e.__class__.__name__}") from e
    u = getattr(resp, "usage", None)
    pt, ct = getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0
    _log(purpose, "live", pt, ct)
    text = resp.choices[0].message.content or "{}"
    try:
        return json.loads(text), {"prompt_tokens": pt, "completion_tokens": ct, "latency_ms": round((time.time() - t0) * 1000)}
    except json.JSONDecodeError as e:
        raise LLMError("The model returned malformed JSON.") from e
