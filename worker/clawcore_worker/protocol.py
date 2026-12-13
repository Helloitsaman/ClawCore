"""Versioned NDJSON envelope (docs/PROTOCOL.md). stdout is protocol-only."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import uuid
from datetime import UTC, datetime
from typing import Any, BinaryIO

VERSION = 1
MAX_LINE = 256 * 1024


class ProtocolError(ValueError):
    pass


def make(type_: str, chat_id: str | None = None, payload: dict | None = None) -> dict:
    env: dict[str, Any] = {
        "version": VERSION,
        "id": uuid.uuid4().hex,
        "type": type_,
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "payload": payload or {},
    }
    if chat_id is not None:
        env["chat_id"] = chat_id
    return env


def parse(line: bytes) -> dict:
    if len(line) > MAX_LINE:
        raise ProtocolError("line too long")
    try:
        env = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ProtocolError(f"invalid json: {e.msg if hasattr(e, 'msg') else e}") from None
    if not isinstance(env, dict):
        raise ProtocolError("not an object")
    if env.get("version") != VERSION:
        raise ProtocolError(f"unsupported protocol version {env.get('version')!r}")
    for key, cap in (("id", 128), ("type", 64), ("timestamp", 64)):
        v = env.get(key)
        if not isinstance(v, str) or not v or len(v) > cap:
            raise ProtocolError(f"invalid field: {key}")
    chat = env.get("chat_id")
    if chat is not None and (not isinstance(chat, str) or not chat or len(chat) > 256):
        raise ProtocolError("invalid field: chat_id")
    if not isinstance(env.get("payload", {}), dict):
        raise ProtocolError("invalid field: payload")
    env.setdefault("payload", {})
    return env


def read_capped_line(inp: BinaryIO) -> bytes | None:
    """One line, b"" for an oversized (discarded) line, None at EOF."""
    line = inp.readline(MAX_LINE + 1)
    if not line:
        return None
    if len(line) > MAX_LINE and not line.endswith(b"\n"):
        while (rest := inp.readline(MAX_LINE)) and not rest.endswith(b"\n"):
            pass
        return b""
    return line


class Transport:
    """stdin is read on a thread (portable, incl. Windows pipes); envelopes are
    handed to the loop. Malformed lines are logged and dropped; None marks EOF."""

    def __init__(self, loop: asyncio.AbstractEventLoop, inp: BinaryIO, out: BinaryIO, log):
        self.loop, self.inp, self.out, self.log = loop, inp, out, log
        self.queue: asyncio.Queue[dict | None] = asyncio.Queue()

    def start(self) -> None:
        threading.Thread(target=self._reader, daemon=True, name="stdin-reader").start()

    def _reader(self) -> None:
        while True:
            line = read_capped_line(self.inp)
            if line is None:
                break
            if not line.strip():
                if line == b"":
                    self.log("warn", "ipc_malformed", error="line too long")
                continue
            try:
                env = parse(line)
            except ProtocolError as e:
                self.log("warn", "ipc_malformed", error=str(e))
                continue
            self.loop.call_soon_threadsafe(self.queue.put_nowait, env)
        self.loop.call_soon_threadsafe(self.queue.put_nowait, None)

    def send(self, env: dict) -> None:
        self.out.write(json.dumps(env, ensure_ascii=False).encode() + b"\n")
        self.out.flush()


def log(level: str, event: str, **fields: Any) -> None:
    """JSON log line on stderr. Never pass message text or secrets."""
    rec = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "level": level,
        "component": "worker",
        "event": event,
        **fields,
    }
    print(json.dumps(rec, default=str), file=sys.stderr, flush=True)
