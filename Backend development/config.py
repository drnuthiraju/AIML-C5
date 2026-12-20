"""Settings read from the project's .env file."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    openai_base_url: str  # empty = api.openai.com; set to an Ollama /v1 URL to plan with a local model
    openai_model: str
    llm_mode: str  # "live" or "mock" (mock = offline deterministic planner, no API usage)
    llm_call_budget: int  # 0 = unlimited
    demo_mode: bool
    bus_backend: str  # "auto" | "redis" | "memory"
    redis_url: str
    data_dir: Path
    frontend_dist: Path
    jwt_secret: str
    agent_timeout_s: float
    max_retries: int

    @property
    def db_path(self) -> Path:
        return self.data_dir / "relay.db"

    @property
    def enterprise_db_path(self) -> Path:
        return self.data_dir / "enterprise.db"


def load_settings() -> Settings:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    base_url = os.getenv("OPENAI_BASE_URL", "").strip()
    mode = os.getenv("LLM_MODE", "live").strip().lower()
    if mode not in ("live", "mock"):
        mode = "live"
    if mode == "live" and not key and not base_url:
        mode = "mock"
    data_dir = Path(os.getenv("RELAY_DATA_DIR", str(ROOT / "data")))
    data_dir.mkdir(parents=True, exist_ok=True)
    secret = os.getenv("JWT_SECRET", "").strip()
    if not secret:
        f = data_dir / "jwt_secret"
        if not f.exists():
            f.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        secret = f.read_text(encoding="utf-8").strip()
    bus = os.getenv("BUS_BACKEND", "auto").strip().lower()
    return Settings(
        openai_api_key=key,
        openai_base_url=base_url,
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip() or "gpt-4.1-mini",
        llm_mode=mode,
        llm_call_budget=_int("LLM_CALL_BUDGET", 0),
        demo_mode=_flag("DEMO_MODE"),
        bus_backend=bus if bus in ("auto", "redis", "memory") else "auto",
        redis_url=os.getenv("REDIS_URL", "redis://127.0.0.1:6390/0").strip(),
        data_dir=data_dir,
        frontend_dist=ROOT / "frontend" / "dist",
        jwt_secret=secret,
        agent_timeout_s=float(os.getenv("AGENT_TIMEOUT_S", "8") or 8),
        max_retries=_int("MAX_RETRIES", 2),
    )


settings = load_settings()
