"""[worker] section of the shared config file (the gateway validates the rest)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

DEFAULT_PROMPT = (
    "You are ClawCore, a concise personal assistant replying over WhatsApp. "
    "Keep answers short and plain-text. Use a tool only when it is needed. "
    "Actions that change anything are proposed and need the user's approval; never claim one is done."
)


@dataclass
class WorkerConfig:
    provider: str = "fake"
    fast_model: str = "claude-opus-5-5"
    fast_effort: str = "low"
    heavy_model: str = "claude-opus-5-5"
    heavy_effort: str = "medium"
    refusal_fallback: bool = True
    api_profile: str = "anthropic"
    api_base_url: str = ""
    max_output_tokens: int = 4096
    model_timeout_secs: float = 60.0
    tool_timeout_secs: float = 10.0
    max_tool_iterations: int = 4
    max_tools_per_turn: int = 3
    history_turns: int = 8
    history_chars: int = 6000
    summary_chars: int = 1500
    summary_timeout_secs: float = 60.0
    memory_retention_days: int = 90
    progress_after_secs: float = 3.0
    # default-deny: only tools listed here are registered; read-only by default
    enabled_tools: list[str] = field(default_factory=lambda: ["get_time", "memory_search"])
    system_prompt: str = DEFAULT_PROMPT
    # backstop TTL for proposals held by the worker; the gateway's TTL is authoritative
    proposal_ttl_secs: int = 600


EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def load(path: Path) -> WorkerConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    section = dict(data.get("worker", {}))
    for gateway_owned in ("command", "cwd"):
        section.pop(gateway_owned, None)
    known = {f.name for f in fields(WorkerConfig)}
    unknown = set(section) - known
    if unknown:
        raise ValueError(f"unknown [worker] keys: {', '.join(sorted(unknown))}")
    cfg = WorkerConfig(**section)
    ttl = int(data.get("gateway", {}).get("approval_ttl_secs", 300))
    cfg.proposal_ttl_secs = max(cfg.proposal_ttl_secs, ttl + 60)
    if cfg.provider not in ("fake", "anthropic", "openai_compatible"):
        raise ValueError("worker.provider must be 'fake', 'anthropic', or 'openai_compatible'")
    if cfg.provider == "openai_compatible" and not cfg.api_base_url:
        raise ValueError("worker.api_base_url is required for openai_compatible")
    if {cfg.fast_effort, cfg.heavy_effort} - EFFORTS:
        raise ValueError(f"worker effort must be one of {sorted(EFFORTS)}")
    if not (1 <= cfg.max_tool_iterations <= 10 and 0 <= cfg.max_tools_per_turn <= 8):
        raise ValueError("worker.max_tool_iterations must be 1..10 and max_tools_per_turn 0..8")
    if cfg.model_timeout_secs <= 0 or cfg.tool_timeout_secs <= 0:
        raise ValueError("worker timeouts must be positive")
    return cfg
