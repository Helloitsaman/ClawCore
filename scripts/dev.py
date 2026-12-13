#!/usr/bin/env python3
"""ClawCore developer entry point (cross-platform).

  python scripts/dev.py build    build gateway (Rust) and bridge (Go -> bin/)
  python scripts/dev.py check    format check + lint for all three components
  python scripts/dev.py test     unit tests for all three + end-to-end simulator tests
  python scripts/dev.py run      build, then start the simulator (config/sim.toml)
  python scripts/dev.py ui       start the desktop UI (setup wizard, simulator, controls)
  python scripts/dev.py fmt      apply formatters

Needs cargo, go and uv (for ruff) on PATH; ~/.cargo/bin is also searched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ".exe" if os.name == "nt" else ""
GATEWAY_BIN = ROOT / "gateway" / "target" / "debug" / f"clawcore{EXE}"


def tool(name: str) -> str:
    found = shutil.which(name) or shutil.which(name, path=str(Path.home() / ".cargo" / "bin"))
    if not found:
        sys.exit(f"dev.py: `{name}` not found on PATH; see README 'Prerequisites'")
    return found


def sh(*cmd: str, cwd: Path = ROOT) -> None:
    print(f"$ {' '.join(cmd)}  (in {cwd.relative_to(ROOT) or '.'})", flush=True)
    r = subprocess.run(cmd, cwd=cwd)
    if r.returncode != 0:
        sys.exit(r.returncode)


def build() -> None:
    sh(tool("cargo"), "build", cwd=ROOT / "gateway")
    sh(tool("go"), "build", "-o", str(ROOT / "bin" / f"clawcore-bridge{EXE}"), ".", cwd=ROOT / "bridge")


def check() -> None:
    sh(tool("cargo"), "fmt", "--check", cwd=ROOT / "gateway")
    sh(tool("cargo"), "clippy", "--all-targets", "--", "-D", "warnings", cwd=ROOT / "gateway")
    unformatted = subprocess.run([tool("gofmt"), "-l", "."], cwd=ROOT / "bridge", capture_output=True, text=True)
    if unformatted.stdout.strip():
        sys.exit(f"gofmt: unformatted files:\n{unformatted.stdout}")
    sh(tool("go"), "vet", "./...", cwd=ROOT / "bridge")
    sh(tool("uvx"), "ruff", "format", "--check", ".", cwd=ROOT / "worker")
    sh(tool("uvx"), "ruff", "check", ".", cwd=ROOT / "worker")
    sh(tool("uvx"), "ruff", "format", "--check", ".", cwd=ROOT / "ui")
    sh(tool("uvx"), "ruff", "check", ".", cwd=ROOT / "ui")


def fmt() -> None:
    sh(tool("cargo"), "fmt", cwd=ROOT / "gateway")
    sh(tool("gofmt"), "-w", ".", cwd=ROOT / "bridge")
    sh(tool("uvx"), "ruff", "format", ".", cwd=ROOT / "worker")
    sh(tool("uvx"), "ruff", "format", ".", cwd=ROOT / "ui")


def test() -> None:
    build()
    sh(tool("cargo"), "test", cwd=ROOT / "gateway")
    sh(tool("go"), "test", "./...", cwd=ROOT / "bridge")
    venv = ROOT / "worker" / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    worker_py = str(venv) if venv.exists() else sys.executable  # venv adds the anthropic SDK tests
    sh(worker_py, "-m", "unittest", "discover", "-s", "tests", "-t", ".", cwd=ROOT / "worker")
    sh(sys.executable, "eval/eval_router.py", cwd=ROOT / "worker")
    sh(sys.executable, "-m", "unittest", "discover", "-s", "tests/e2e", "-v")
    sh(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", cwd=ROOT / "ui")


def run() -> None:
    build()
    try:
        sys.exit(subprocess.call([str(GATEWAY_BIN), "run", "--config", str(ROOT / "config" / "sim.toml")]))
    except KeyboardInterrupt:  # the gateway got Ctrl+C too and shuts its children down
        sys.exit(130)


def ui() -> None:
    if not GATEWAY_BIN.exists():
        print("ClawCore is not built yet; the UI's Setup screen has a Build button.")
    sys.exit(subprocess.call([sys.executable, "-m", "clawcore_ui"], cwd=ROOT / "ui"))


if __name__ == "__main__":
    cmds = {"build": build, "check": check, "test": test, "run": run, "fmt": fmt, "ui": ui}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()
