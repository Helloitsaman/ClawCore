#!/usr/bin/env python3
"""Measure simulator end-to-end latency (fake provider) and print `clawcore status`.

  python scripts/bench_sim.py [N] [debounce_ms]

Separates gateway/IPC/worker overhead from debounce: with the fake provider,
model time is ~0, so worker_ms is pure local overhead. Real-provider latency
must be measured separately with a configured account.
"""

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests" / "e2e"))
from test_e2e import GATEWAY, PY, Gateway  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
debounce = int(sys.argv[2]) if len(sys.argv) > 2 else 0
tmp = Path(tempfile.mkdtemp(prefix="clawcore-bench-"))
cfg = (ROOT / "config" / "sim.toml").read_text(encoding="utf-8")
cfg = cfg.replace('data_dir = "../.data/sim"', f"data_dir = {json.dumps(str(tmp / 'data'))}")
cfg = cfg.replace('command = ["../bin/clawcore-bridge"]', f"command = [{json.dumps(str(ROOT / 'bin' / 'clawcore-bridge'))}]")
cfg = cfg.replace('cwd = "../worker"', f"cwd = {json.dumps(str(ROOT / 'worker'))}")
cfg = cfg.replace('command = ["python",', f'command = ["{PY}",')
cfg = re.sub(r"debounce_ms = \d+", f"debounce_ms = {debounce}", cfg)
path = tmp / "bench.toml"
path.write_text(cfg, encoding="utf-8")

g = Gateway(path, tmp, 1)
wall = []
for i in range(n):
    t0 = time.perf_counter()
    g.send(f"bench {i}")
    g.expect(rf"Echo: bench {i}$")
    wall.append((time.perf_counter() - t0) * 1000)
g.quit()
wall.sort()
print(f"console->reply wall clock, n={n}, debounce={debounce}ms: "
      f"p50={wall[n // 2]:.1f}ms p95={wall[int(n * 0.95) - 1]:.1f}ms")
worker = sorted(e["worker_ms"] for e in g.logs() if e.get("event") == "turn_finished")
print(f"gateway-measured worker round trip (IPC + worker, excl. debounce): p50={worker[len(worker) // 2]}ms "
      f"p95={worker[int(len(worker) * 0.95) - 1]}ms")
print(subprocess.run([str(GATEWAY), "status", "--config", str(path)], capture_output=True, text=True).stdout)
