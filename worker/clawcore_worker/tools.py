"""Tool registry: typed READ/WRITE tools, argument validation, digests and the
worker-side proposal book. WRITE tools never run inside a turn; they become a
proposal that only an approved `tool.execute` from the gateway can run."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from .memory import Memory

READ, WRITE = "read", "write"


@dataclass
class Param:
    type: type
    required: bool = True
    max_len: int = 1000
    description: str = ""


@dataclass
class ToolContext:
    chat_id: str
    memory: Memory


@dataclass
class Tool:
    name: str
    kind: str
    description: str
    params: dict[str, Param]
    run: Callable[[ToolContext, dict], Awaitable[str]]
    preview: Callable[[dict], str] | None = None

    def schema(self) -> dict:
        props = {}
        for n, p in self.params.items():
            props[n] = {"type": "string", "maxLength": p.max_len} if p.type is str else {"type": "integer"}
            if p.description:
                props[n]["description"] = p.description
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": props,
                "required": [n for n, p in self.params.items() if p.required],
                "additionalProperties": False,
            },
        }


def validate(tool: Tool, args: object) -> dict:
    """Strict validation of model-supplied arguments (a trust boundary)."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    extra = set(args) - set(tool.params)
    if extra:
        raise ValueError(f"unknown arguments: {', '.join(sorted(extra))}")
    out = {}
    for name, p in tool.params.items():
        if name not in args:
            if p.required:
                raise ValueError(f"missing argument: {name}")
            continue
        v = args[name]
        if p.type is int and (not isinstance(v, int) or isinstance(v, bool)):
            raise ValueError(f"{name} must be an integer")
        if p.type is str:
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"{name} must be a non-empty string")
            if len(v) > p.max_len:
                raise ValueError(f"{name} is longer than {p.max_len} characters")
        out[name] = v
    return out


def digest(tool: str, args: dict) -> str:
    """Must match gateway/src/approval.rs::digest (sorted keys, compact, UTF-8)."""
    canon = json.dumps(
        {"tool": tool, "args": args}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canon.encode()).hexdigest()


# --- built-in tools -------------------------------------------------------


async def _get_time(ctx: ToolContext, args: dict) -> str:
    now = datetime.now().astimezone()
    return now.strftime("%A %d %B %Y, %H:%M %Z (UTC%z)")


async def _memory_search(ctx: ToolContext, args: dict) -> str:
    hits = ctx.memory.search(ctx.chat_id, args["query"])
    return "\n".join(hits) if hits else "No matching notes or messages."


async def _save_note(ctx: ToolContext, args: dict) -> str:
    ctx.memory.add_note(ctx.chat_id, args["text"])
    return "Saved your note."


BUILTINS: dict[str, Tool] = {
    t.name: t
    for t in [
        Tool("get_time", READ, "Current local date and time.", {}, _get_time),
        Tool(
            "memory_search",
            READ,
            "Search this chat's saved notes and past messages.",
            {"query": Param(str, max_len=200, description="words to look for")},
            _memory_search,
        ),
        Tool(
            "save_note",
            WRITE,
            "Save a note for the user (requires the user's approval).",
            {"text": Param(str, max_len=1000, description="the note to save")},
            _save_note,
            preview=lambda a: f'save the note "{a["text"][:200]}"',
        ),
    ]
}


class Registry:
    """Default-deny: only builtins named in config are registered."""

    def __init__(self, enabled: list[str]):
        unknown = [n for n in enabled if n not in BUILTINS]
        if unknown:
            raise ValueError(f"unknown tools in worker.enabled_tools: {', '.join(unknown)}")
        self.tools = {n: BUILTINS[n] for n in enabled}

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def select(self, names: list[str], cap: int) -> list[Tool]:
        return [self.tools[n] for n in names if n in self.tools][:cap]


class ApprovalError(Exception):
    pass


class ProposalBook:
    """Worker-side record of proposals it created. Execution requires a matching,
    unexpired, never-used entry (defence in depth behind the gateway gate). Kept in
    memory only: after a worker restart no old proposal can run."""

    def __init__(self, ttl_secs: int):
        self.ttl = ttl_secs
        self.items: dict[str, tuple[str, str, dict, str, float]] = {}

    def create(self, chat_id: str, tool: Tool, args: dict) -> dict:
        now = time.monotonic()
        self.items = {k: v for k, v in self.items.items() if v[4] > now}
        pid = uuid.uuid4().hex
        d = digest(tool.name, args)
        self.items[pid] = (chat_id, tool.name, args, d, now + self.ttl)
        preview = tool.preview(args) if tool.preview else f"run {tool.name}"
        return {"proposal_id": pid, "tool": tool.name, "args": args, "digest": d, "preview": preview}

    def take(self, pid: str, chat_id: str, tool: str, args: object, d: str) -> dict:
        item = self.items.pop(pid, None)  # one-time: removed even if checks fail
        if item is None:
            raise ApprovalError("unknown or already used proposal")
        p_chat, p_tool, p_args, p_digest, expires = item
        if time.monotonic() > expires:
            raise ApprovalError("proposal expired")
        if (
            (chat_id, tool, d) != (p_chat, p_tool, p_digest)
            or not isinstance(args, dict)
            or digest(tool, args) != p_digest
            or args != p_args
        ):
            raise ApprovalError("approval does not match the proposal")
        return p_args
