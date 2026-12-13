"""Entry point: python -m clawcore_worker --config PATH --data-dir DIR --media-dir DIR

One-shot modes (no protocol, plain output):
  --check-config --config PATH   validate the [worker] section, exit 0/1
  --list-tools                   print the built-in tools as JSON
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import config
from .agent import Worker
from .memory import Memory
from .protocol import Transport, log
from .providers import AnthropicProvider, FakeProvider, OpenAICompatibleProvider
from .tools import BUILTINS, Registry


async def serve(cfg, memory, provider, media_dir: Path, proto_out) -> None:
    transport = Transport(asyncio.get_running_loop(), sys.stdin.buffer, proto_out, log)
    transport.start()
    await Worker(cfg, transport, memory, provider, media_dir).run()


def main() -> int:
    ap = argparse.ArgumentParser(prog="clawcore_worker")
    ap.add_argument("--config")
    ap.add_argument("--data-dir")
    ap.add_argument("--media-dir")
    ap.add_argument("--check-config", action="store_true")
    ap.add_argument("--list-tools", action="store_true")
    args = ap.parse_args()
    if args.list_tools:
        print(
            json.dumps(
                [{"name": t.name, "kind": t.kind, "description": t.description} for t in BUILTINS.values()]
            )
        )
        return 0
    if args.check_config:
        try:
            Registry(config.load(Path(args.config or "")).enabled_tools)
        except (ValueError, TypeError, OSError) as e:
            print(f"invalid worker config: {e}", file=sys.stderr)
            return 1
        print("worker config ok")
        return 0
    if not (args.config and args.data_dir and args.media_dir):
        ap.error("--config, --data-dir and --media-dir are required")
    proto_out = sys.stdout.buffer
    sys.stdout = sys.stderr  # stray prints must never corrupt the protocol stream
    try:
        cfg = config.load(Path(args.config))
        data = Path(args.data_dir)
        data.mkdir(parents=True, exist_ok=True)
        memory = Memory(data / "memory.db", cfg.memory_retention_days)
        provider = (
            AnthropicProvider(cfg)
            if cfg.provider == "anthropic"
            else OpenAICompatibleProvider(cfg)
            if cfg.provider == "openai_compatible"
            else FakeProvider()
        )
    except (ValueError, RuntimeError, OSError) as e:
        log("error", "worker_startup_failed", error=str(e))
        return 2
    try:
        asyncio.run(serve(cfg, memory, provider, Path(args.media_dir), proto_out))
    finally:
        memory.close()
    log("info", "worker_exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
