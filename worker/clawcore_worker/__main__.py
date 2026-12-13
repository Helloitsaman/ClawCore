"""Entry point: python -m clawcore_worker --config PATH --data-dir DIR --media-dir DIR"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from . import config
from .agent import Worker
from .memory import Memory
from .protocol import Transport, log
from .providers import AnthropicProvider, FakeProvider


async def serve(cfg, memory, provider, media_dir: Path, proto_out) -> None:
    transport = Transport(asyncio.get_running_loop(), sys.stdin.buffer, proto_out, log)
    transport.start()
    await Worker(cfg, transport, memory, provider, media_dir).run()


def main() -> int:
    ap = argparse.ArgumentParser(prog="clawcore_worker")
    ap.add_argument("--config", required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--media-dir", required=True)
    args = ap.parse_args()
    proto_out = sys.stdout.buffer
    sys.stdout = sys.stderr  # stray prints must never corrupt the protocol stream
    try:
        cfg = config.load(Path(args.config))
        data = Path(args.data_dir)
        data.mkdir(parents=True, exist_ok=True)
        memory = Memory(data / "memory.db", cfg.memory_retention_days)
        provider = AnthropicProvider(cfg) if cfg.provider == "anthropic" else FakeProvider()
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
