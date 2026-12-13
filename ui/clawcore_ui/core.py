"""UI logic without Tk: config file, wizard state, prerequisites, the daemon
control channel, pairing, and diagnostics. Everything here is testable with
fakes; app.py only draws it.

Security model: the UI starts `clawcore run --control` as its own child and
talks NDJSON over that child's stdin/stdout. No socket, pipe name or port is
opened, so only this process can control the daemon it started. Secrets are
never passed as arguments, written to config, or logged.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "worker"))  # shared credential-store code lives with the worker
from clawcore_worker import secretstore  # noqa: E402

EXE = ".exe" if os.name == "nt" else ""
GATEWAY = ROOT / "gateway" / "target" / "debug" / f"clawcore{EXE}"
BRIDGE = ROOT / "bin" / f"clawcore-bridge{EXE}"
VENV_PY = ROOT / "worker" / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
CONFIG = ROOT / "config" / "clawcore.toml"
TEMPLATE = ROOT / "config" / "clawcore.example.toml"
# shortcut: UI files live in the dev checkout's .data/ui; move to the platform
# data dir when the UI is packaged.
UI_DIR = ROOT / ".data" / "ui"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

API_PRESETS = {
    "Anthropic": ("anthropic", "anthropic", ""),
    "OpenAI": ("openai_compatible", "openai", "https://api.openai.com/v1"),
    "OpenRouter": ("openai_compatible", "openrouter", "https://openrouter.ai/api/v1"),
    "Gemini": ("openai_compatible", "gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    "Groq": ("openai_compatible", "groq", "https://api.groq.com/openai/v1"),
    "DeepSeek": ("openai_compatible", "deepseek", "https://api.deepseek.com/v1"),
    "Custom OpenAI-compatible": ("openai_compatible", "custom", ""),
}
SECRET_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


def scrub(text: str) -> str:
    """Defense in depth: no API-key-shaped string leaves the UI."""
    return SECRET_RE.sub("[redacted]", text)


# ---------------------------------------------------------------- config file


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)  # JSON string escapes are valid TOML basic strings
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    raise ValueError(f"unsupported config value: {v!r}")


def toml_dump(data: dict) -> str:
    """Tables of scalars and lists: all the ClawCore schema uses."""
    out = ["# Managed by the ClawCore UI. The previous version is kept as clawcore.toml.bak.", ""]
    for section, table in data.items():
        if not isinstance(table, dict):
            raise ValueError(f"top-level key {section!r} must be a table")
        out.append(f"[{section}]")
        out += [f"{k} = {toml_value(v)}" for k, v in table.items()]
        out.append("")
    return "\n".join(out)


def load_config(path: Path = CONFIG) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def worker_command() -> list[str]:
    if VENV_PY.exists():
        return ["../worker/.venv/" + ("Scripts/python" if os.name == "nt" else "bin/python"), "-m", "clawcore_worker"]
    return ["python" if os.name == "nt" else "python3", "-m", "clawcore_worker"]


def build_config(mode: str, chats: list[str], existing: dict | None = None) -> dict:
    """Defaults come from the shipped template; existing settings win over
    them; the wizard's answers win over both. Unknown keys are preserved."""
    data = load_config(TEMPLATE)
    for section, table in (existing or {}).items():
        data.setdefault(section, {}).update(table)
    g, b, w = data["gateway"], data["bridge"], data["worker"]
    g["allowed_chats"] = list(chats)
    sim = mode == "simulator"
    if sim or g.get("data_dir", "").endswith("sim-ui"):
        g["data_dir"] = "../.data/sim-ui" if sim else ""
    b["adapter"] = "sim" if sim else "whatsapp"
    w["provider"] = "fake" if sim else "anthropic"
    w["command"] = worker_command()
    return data


def run_cli(*args: str, config: Path = CONFIG, timeout: float = 60, stdin: str | None = None) -> tuple[int, str]:
    """Run the existing CLI; returns (exit code, combined output)."""
    if not GATEWAY.exists():
        return 127, "ClawCore is not built yet. Use 'Build ClawCore' on the Setup screen."
    try:
        r = subprocess.run(
            [str(GATEWAY), *args, "--config", str(config)],
            capture_output=True,
            text=True,
            timeout=timeout,
            input=stdin,
            creationflags=NO_WINDOW,
            cwd=ROOT,
        )
    except subprocess.TimeoutExpired:
        return 124, f"`clawcore {args[0]}` did not finish within {timeout:.0f} s."
    return r.returncode, scrub((r.stdout + r.stderr).strip()).replace("clawcore: ", "")


def validate_config(data: dict, path: Path = CONFIG) -> tuple[bool, str]:
    """Validate with the existing `clawcore check-config` before anything is saved.
    The candidate is written next to the real file so relative paths resolve alike."""
    try:
        text = toml_dump(data)
        tomllib.loads(text)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        return False, str(e)
    return validate_text(text, path)


def validate_text(text: str, path: Path = CONFIG) -> tuple[bool, str]:
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return False, f"Not valid TOML: {e}"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.candidate.toml")
    tmp.write_text(text, encoding="utf-8")
    try:
        rc, out = run_cli("check-config", config=tmp)
    finally:
        tmp.unlink(missing_ok=True)
    return rc == 0, out


def save_config(data: dict | str, path: Path = CONFIG) -> tuple[bool, str]:
    """Validate, back up the current file, then replace it. Nothing is written
    if validation fails."""
    text = data if isinstance(data, str) else toml_dump(data)
    if SECRET_RE.search(text):
        return False, "The configuration must not contain an API key. Use the Provider screen to store keys."
    ok, msg = validate_text(text, path)
    if not ok:
        return False, msg
    if path.exists():
        shutil.copy2(path, path.with_suffix(".toml.bak"))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True, msg


CHAT_RE = re.compile(r"^(sim:[A-Za-z0-9_-]{1,32}|wa:\d{5,20}@s\.whatsapp\.net|wa:[\d-]{5,40}@g\.us)$")


def chat_problem(chat: str, mode: str) -> str | None:
    c = chat.strip()
    if not CHAT_RE.match(c):
        return (
            'Chat IDs look like "wa:15551234567@s.whatsapp.net" (country code + number, no +), '
            'a group "wa:<id>@g.us", or "sim:<name>" for the simulator.'
        )
    if mode == "simulator" and not c.startswith("sim:"):
        return 'Simulator mode only uses "sim:" chats.'
    if mode == "whatsapp" and c.startswith("sim:"):
        return 'WhatsApp mode needs real chat IDs ("wa:...").'
    return None


# ---------------------------------------------------------------- wizard


STEPS = ["welcome", "mode", "provider", "whatsapp", "chats", "review"]
STEP_TITLES = {
    "welcome": "Welcome",
    "mode": "Choose a mode",
    "provider": "AI provider",
    "whatsapp": "Link WhatsApp",
    "chats": "Allowed chats",
    "review": "Review and finish",
}


@dataclass
class WizardState:
    step: str = "welcome"
    mode: str = ""  # "simulator" | "whatsapp"
    chats: list[str] = field(default_factory=list)
    account: str = ""  # reported by pairing; never added without confirmation
    paired: bool = False
    completed: bool = False
    fast_model: str = "claude-opus-5-5"
    heavy_model: str = "claude-opus-5-5"

    def steps(self) -> list[str]:
        if self.mode == "simulator":
            return ["welcome", "mode", "chats", "review"]
        return STEPS

    def move(self, delta: int) -> None:
        s = self.steps()
        i = s.index(self.step) if self.step in s else 0
        self.step = s[max(0, min(len(s) - 1, i + delta))]

    def blocker(self) -> str | None:
        """Why the current step can't advance, in plain language (None = ok)."""
        if self.step == "mode" and self.mode not in ("simulator", "whatsapp"):
            return "Choose Simulator or WhatsApp to continue."
        if self.step == "whatsapp" and not self.paired:
            return "Link a WhatsApp account first (or go back and choose Simulator)."
        if self.step == "chats":
            return self.chats_problem()
        return None

    def chats_problem(self) -> str | None:
        if not self.chats:
            return "Add at least one allowed chat. Every other chat is ignored."
        for c in self.chats:
            if p := chat_problem(c, self.mode):
                return f"{c}: {p}"
        return None

    def finish_problem(self) -> str | None:
        """Setup is never marked complete while this returns a reason."""
        if self.mode not in ("simulator", "whatsapp"):
            return "Choose a mode first (step 2)."
        if self.mode == "whatsapp" and not self.paired:
            return "WhatsApp is not linked yet (step 4)."
        return self.chats_problem()

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode, self.completed = mode, False
            self.chats = ["sim:me"] if mode == "simulator" else [c for c in self.chats if c.startswith("wa:")]

    def save(self, path: Path | None = None) -> None:
        path = path or UI_DIR / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> WizardState:
        path = path or UI_DIR / "state.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return cls()


# ---------------------------------------------------------------- prerequisites


@dataclass
class Prereq:
    name: str
    ok: bool
    detail: str
    fix: str
    needed_for: str


def _find(name: str, *extra: Path) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for d in extra:
        p = d / f"{name}{EXE}"
        if p.exists():
            return str(p)
    return None


def prerequisites() -> list[Prereq]:
    local = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    cargo = _find("cargo", Path.home() / ".cargo" / "bin")
    go = _find("go", local / "go-sdk" / "go" / "bin", Path("C:/Program Files/Go/bin"))
    uv = _find("uv", Path.home() / ".local" / "bin", Path.home() / ".cargo" / "bin")
    sdk = (ROOT / "worker" / ".venv").exists() and any((ROOT / "worker" / ".venv").glob("**/site-packages/anthropic"))
    return [
        Prereq(
            "Python 3.11+",
            sys.version_info >= (3, 11),
            sys.version.split()[0],
            "Install Python 3.11 or newer from python.org.",
            "the assistant worker",
        ),
        Prereq(
            "ClawCore gateway",
            GATEWAY.exists(),
            "built" if GATEWAY.exists() else "not built",
            "Click 'Build ClawCore' (needs Rust and Go).",
            "everything",
        ),
        Prereq(
            "ClawCore bridge",
            BRIDGE.exists(),
            "built" if BRIDGE.exists() else "not built",
            "Click 'Build ClawCore' (needs Rust and Go).",
            "everything",
        ),
        Prereq(
            "Rust (cargo)",
            bool(cargo),
            cargo or "missing",
            "Install from https://rustup.rs, then reopen this window.",
            "building the gateway",
        ),
        Prereq(
            "Go",
            bool(go),
            go or "missing",
            "Install from https://go.dev/dl, then reopen this window.",
            "building the bridge",
        ),
        Prereq(
            "uv",
            bool(uv),
            uv or "missing",
            "Install from https://docs.astral.sh/uv, then reopen this window.",
            "installing the Anthropic SDK",
        ),
        Prereq(
            "Anthropic SDK",
            sdk,
            "installed in worker/.venv" if sdk else "missing",
            "In a terminal: cd worker; uv sync --extra anthropic",
            "WhatsApp + AI mode only",
        ),
    ]


# ---------------------------------------------------------------- plain language

EXPLAIN = {
    "chat_rejected": "Ignored a message from a chat that is not on the allowed list.",
    "bridge_not_paired": "WhatsApp is not linked. Stop ClawCore, then use WhatsApp > Link.",
    "child_failed": "The {child} kept crashing and was stopped. Check Activity, then Restart.",
    "child_down": "The {child} stopped unexpectedly and is being restarted.",
    "child_ready": "The {child} is ready.",
    "gateway_start": "ClawCore started.",
    "gateway_shutdown": "ClawCore is shutting down.",
    "turn_timeout": "A reply took too long and was stopped.",
    "delivery_failed": "A WhatsApp message could not be delivered.",
    "whatsapp_logged_out": "WhatsApp logged this device out. Link it again on the WhatsApp screen.",
    "whatsapp_stream_replaced": "Another client took over the WhatsApp session.",
    "worker_startup_failed": "The assistant worker could not start: {error}",
    "provider_error": "The AI provider returned an error.",
    "approval_granted": "An action was approved in chat.",
    "turn_finished": "Replied ({route} route, {total_ms} ms).",
    "inbound_duplicate": "Ignored a duplicate message.",
    "media_rejected": "Ignored an attachment with an unsafe path.",
    "bridge_status": "WhatsApp connection: {state}.",
}


def explain(ev: dict) -> str:
    name = ev.get("event", "")
    tmpl = EXPLAIN.get(name)
    if tmpl:
        try:
            return tmpl.format_map({k: v for k, v in ev.items() if isinstance(v, str | int)} | _Blank())
        except (KeyError, ValueError):
            pass
    return name.replace("_", " ").capitalize() if name else str(ev.get("message", ""))


class _Blank(dict):
    def __missing__(self, key):
        return "?"


# ---------------------------------------------------------------- daemon


def default_launcher(args: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        cwd=ROOT,
        creationflags=NO_WINDOW,
    )


class Daemon:
    """Owns one `clawcore run --control` child. Events (kind, payload) arrive on
    `events`; the UI polls it from its own thread."""

    def __init__(self, config: Path = CONFIG, launcher=default_launcher, log_path: Path | None = None):
        self.config, self.launcher = config, launcher
        self.log_path = log_path or UI_DIR / "gateway.log"
        self.events: queue.Queue = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.status: dict = {}
        self.last_error = ""
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self.status, self.last_error = {}, ""
            self.proc = self.launcher([str(GATEWAY), "run", "--control", "--config", str(self.config)])
            p = self.proc
        threading.Thread(target=self._read_out, args=(p,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(p,), daemon=True).start()
        return True

    def send(self, msg: dict) -> bool:
        p = self.proc
        if not self.running or p is None or p.stdin is None:
            return False
        try:
            p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()
            return True
        except OSError:
            return False

    def say(self, line: str) -> bool:
        return self.send({"type": "console", "line": line})

    def stop(self, timeout: float = 15) -> int | None:
        p = self.proc
        if p is None:
            return None
        self.send({"type": "shutdown"})
        try:
            if p.stdin:
                p.stdin.close()  # EOF is also a shutdown request
        except OSError:
            pass
        try:
            return p.wait(timeout)
        except subprocess.TimeoutExpired:
            p.kill()  # children exit on stdin EOF and kill_on_drop
            return p.wait(5)

    def _read_out(self, p) -> None:
        for line in p.stdout:
            try:
                v = json.loads(line)
            except ValueError:
                continue
            kind, payload = v.get("type", ""), v.get("payload", {})
            if kind == "status":
                self.status = payload
            self.events.put((kind, payload))
        p.stdout.close()

    def _read_err(self, p) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as log:
            for line in p.stderr:
                line = scrub(line.rstrip())
                if not line:
                    continue
                log.write(line + "\n")
                log.flush()
                try:
                    ev = json.loads(line)
                except ValueError:  # plain CLI error such as "clawcore: another clawcore is running"
                    ev = {"level": "error", "event": "", "message": line.replace("clawcore: ", "")}
                if ev.get("level") == "error":
                    self.last_error = explain(ev)
                self.events.put(("log", ev))
        p.stderr.close()
        rc = p.wait()
        self.events.put(("exit", {"code": rc}))
        _trim(self.log_path)


def _trim(path: Path, keep: int = 2_000_000) -> None:
    """Keep the UI log bounded: drop the oldest half when it grows too large."""
    try:
        if path.stat().st_size > keep:
            data = path.read_bytes()[-keep // 2 :]
            path.write_bytes(data[data.find(b"\n") + 1 :])
    except OSError:
        pass


# ---------------------------------------------------------------- pairing


class Pairing:
    """Runs `clawcore pair --json` (holds the data-dir lock, so the daemon must
    be stopped). Events: qr{rows}, syncing, linked{account}, failed{reason}, exit."""

    def __init__(self, config: Path, launcher=default_launcher):
        self.events: queue.Queue = queue.Queue()
        self.proc = launcher([str(GATEWAY), "pair", "--json", "--config", str(config)])
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        err: list[str] = []
        threading.Thread(target=lambda: err.extend(self.proc.stderr), daemon=True).start()
        for line in self.proc.stdout:
            try:
                v = json.loads(line)
            except ValueError:
                continue
            kind = v.get("type", "").removeprefix("pair.")
            self.events.put((kind, v.get("payload", {})))
        self.proc.stdout.close()
        rc = self.proc.wait()
        time.sleep(0.05)  # let the stderr reader finish
        self.proc.stderr.close()
        msg = next((e.replace("clawcore: ", "").strip() for e in reversed(err) if e.startswith("clawcore:")), "")
        self.events.put(("exit", {"code": rc, "message": scrub(msg)}))

    def cancel(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()


def pairing_config(base: dict) -> dict:
    """A throwaway config for pairing before any chat is allowed: pairing uses
    only the data dir and bridge command, and the gateway requires a non-empty
    allowlist. The placeholder can never match a real chat."""
    data = build_config("whatsapp", base.get("gateway", {}).get("allowed_chats") or ["wa:00000@s.whatsapp.net"], base)
    return data


# ---------------------------------------------------------------- tools and keys


def list_tools() -> list[dict]:
    py = str(VENV_PY) if VENV_PY.exists() else sys.executable
    r = subprocess.run(
        [py, "-m", "clawcore_worker", "--list-tools"],
        cwd=ROOT / "worker",
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=NO_WINDOW,
    )
    return json.loads(r.stdout) if r.returncode == 0 else []


def check_key(key: str | None, models: list[str]) -> dict:
    """The explicit provider check: the key goes over stdin, never argv."""
    if not VENV_PY.exists():
        return {"ok": False, "error": "The Anthropic SDK is not installed. In worker/, run: uv sync --extra anthropic"}
    args = [str(VENV_PY), "-m", "clawcore_worker.keycheck"]
    for m in models:
        args += ["--model", m]
    try:
        r = subprocess.run(
            args,
            input=(key or "") + "\n",
            cwd=ROOT / "worker",
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=NO_WINDOW,
        )
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return {"ok": False, "error": "The check did not complete. Try again."}


def key_status(profile: str = "anthropic") -> str:
    env_name = "ANTHROPIC_API_KEY" if profile == "anthropic" else "CLAWCORE_API_KEY"
    if os.environ.get(env_name):
        return f"A key is set in {env_name} (it takes priority)."
    if not secretstore.available():
        return f"No secure store on this system. Set {env_name} for this provider."
    try:
        stored = secretstore.get(secretstore.key_name(profile)) is not None
    except (secretstore.SecretStoreError, ValueError) as e:
        return str(e)
    return "A key is stored in Windows Credential Manager." if stored else "No key stored for this provider."


def discover_models(profile: str, base_url: str, key: str) -> dict:
    """List model IDs using the selected provider's model-list API."""
    from urllib.parse import urlsplit

    if not key.strip():
        return {"ok": False, "error": "Enter an API key first."}
    if profile == "anthropic":
        url = "https://api.anthropic.com/v1/models?limit=1000"
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    else:
        try:
            parsed = urlsplit(base_url.strip().rstrip("/"))
            local_http = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
            if (parsed.scheme != "https" and not local_http) or not parsed.netloc or parsed.username:
                raise ValueError
        except ValueError:
            return {"ok": False, "error": "Enter a valid http(s) API base URL."}
        url = base_url.strip().rstrip("/") + "/models"
        headers = {"Authorization": f"Bearer {key}"}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            data = json.loads(response.read().decode("utf-8"))
        rows = data.get("data", data.get("models", []))
        ids = sorted({str(row["id"]) for row in rows if isinstance(row, dict) and row.get("id")})
        if not ids:
            return {"ok": False, "error": "The provider returned no model IDs."}
        return {"ok": True, "models": ids}
    except urllib.error.HTTPError as e:
        status = e.code
        e.close()
        if status in (401, 403):
            return {"ok": False, "error": "The provider rejected this key. Check that it is for the selected service."}
        return {"ok": False, "error": f"The provider returned HTTP {status} while listing models."}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"ok": False, "error": "Could not reach the provider. Check the endpoint and internet connection."}
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, KeyError):
        return {"ok": False, "error": "The provider returned an unrecognized model-list response."}


# ---------------------------------------------------------------- diagnostics


def diagnostics(config: Path = CONFIG, log_path: Path | None = None, tail: int = 300) -> dict[str, str]:
    """Files for a redacted bundle. Logs never contain message text (backend
    policy); keys are scrubbed again here; chat IDs in config are masked."""
    log_path = log_path or UI_DIR / "gateway.log"
    cfg = load_config(config)
    if "gateway" in cfg:
        cfg["gateway"]["allowed_chats"] = [
            c.split(":")[0] + ":<hidden>" for c in cfg["gateway"].get("allowed_chats", [])
        ]
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()[-tail:]
    except OSError:
        lines = []
    status = run_cli("status", config=config, timeout=20)[1] if config.exists() else "no config"
    prereq = "\n".join(f"{'ok ' if p.ok else 'MISSING'} {p.name}: {p.detail}" for p in prerequisites())
    files = {
        "prerequisites.txt": prereq,
        "config.toml": toml_dump(cfg) if cfg else "no config",
        "status.txt": status,
        "gateway.log": "\n".join(lines),
        "about.txt": f"created {time.strftime('%Y-%m-%d %H:%M:%S')}\nplatform {sys.platform}\n"
        "Contains no API keys, message text, or WhatsApp session data.",
    }
    return {k: scrub(v) for k, v in files.items()}


def write_bundle(files: dict[str, str], dest: Path) -> None:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, scrub(text))
