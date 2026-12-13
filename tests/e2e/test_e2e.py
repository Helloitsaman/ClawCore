"""End-to-end tests: real gateway + Go sim bridge + Python worker (fake provider).

Run via `python scripts/dev.py test` (builds first). Deterministic: no network,
no credentials. Each scenario drives the gateway's simulator console.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
GATEWAY = ROOT / "gateway" / "target" / "debug" / f"clawcore{EXE}"
PY = "python" if os.name == "nt" else "python3"


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class Gateway:
    def __init__(self, cfg: Path, logdir: Path, n: int):
        self.stderr_path = logdir / f"gateway{n}.log"
        self.err = open(self.stderr_path, "wb")
        self.p = subprocess.Popen([str(GATEWAY), "run", "--config", str(cfg)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=self.err, text=True, encoding="utf-8")
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.wait_log(lambda e: e.get("event") == "child_ready" and e.get("child") == "worker")
        self.wait_log(lambda e: e.get("event") == "child_ready" and e.get("child") == "bridge")

    def _pump(self):
        for line in self.p.stdout:
            self.lines.put(line.rstrip("\n"))

    def send(self, text: str):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()

    def expect(self, pattern: str, timeout: float = 10) -> re.Match:
        deadline = time.time() + timeout
        seen = []
        while time.time() < deadline:
            try:
                line = self.lines.get(timeout=max(0.01, deadline - time.time()))
            except queue.Empty:
                break
            seen.append(line)
            if m := re.search(pattern, line):
                return m
        raise AssertionError(f"timed out waiting for {pattern!r}; saw {seen}")

    def quiet(self, secs: float) -> list[str]:
        time.sleep(secs)
        out = []
        while not self.lines.empty():
            out.append(self.lines.get())
        return out

    def logs(self) -> list[dict]:
        out = []
        for raw in self.stderr_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
        return out

    def wait_log(self, pred, timeout: float = 20, count: int = 1):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if sum(1 for e in self.logs() if pred(e)) >= count:
                return
            time.sleep(0.1)
        raise AssertionError("log condition not met")

    def child_pids(self) -> set[int]:
        return {e["pid"] for e in self.logs() if e.get("event") == "child_ready" and e.get("pid")}

    def quit(self) -> int:
        self.send("/quit")
        code = self.p.wait(timeout=20)
        self.err.close()
        return code


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not GATEWAY.exists():
            raise unittest.SkipTest("gateway not built; run `python scripts/dev.py test`")
        cls.tmp = Path(tempfile.mkdtemp(prefix="clawcore-e2e-"))
        cfg = (ROOT / "config" / "sim.toml").read_text(encoding="utf-8")
        cfg = cfg.replace('data_dir = "../.data/sim"', f"data_dir = {json.dumps(str(cls.tmp / 'data'))}")
        cfg = cfg.replace('command = ["../bin/clawcore-bridge"]',
                          f"command = [{json.dumps(str(ROOT / 'bin' / 'clawcore-bridge'))}]")
        cfg = cfg.replace('cwd = "../worker"', f"cwd = {json.dumps(str(ROOT / 'worker'))}")
        cfg = cfg.replace('command = ["python",', f'command = ["{PY}",')
        cfg = re.sub(r"debounce_ms = \d+", "debounce_ms = 300", cfg)
        cfg = re.sub(r"turn_timeout_ms = \d+", "turn_timeout_ms = 3000", cfg)
        cls.cfg = cls.tmp / "e2e.toml"
        cls.cfg.write_text(cfg, encoding="utf-8")
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def start(self) -> Gateway:
        type(self).n += 1
        return Gateway(self.cfg, self.tmp, self.n)

    def test_full_lifecycle(self):
        g = self.start()
        try:
            self._scenarios(g)
        except BaseException:
            g.p.kill()
            print(g.stderr_path.read_text(encoding="utf-8", errors="replace")[-6000:])
            raise
        pids = g.child_pids()
        self.assertEqual(g.quit(), 0)
        self.assertTrue(pids)
        time.sleep(1)
        self.assertEqual([p for p in pids if pid_alive(p)], [], "orphaned child processes")

        # gateway restart: the pending approval from before must not be executable
        g = self.start()
        g.send(f"approve {self.pending_code}")
        g.expect(r"\[sim:me\] bot: No pending action matches")
        self.assertEqual(g.quit(), 0)
        self.assertTrue(any(e.get("event") == "approvals_recovered" for e in g.logs()))

    def _scenarios(self, g: Gateway):
        # basic round trip through Rust -> Go -> Rust -> Python -> Rust -> Go
        g.send("hello")
        g.expect(r"^\[sim:me\] bot: Echo: hello$")

        # duplicate provider message IDs are processed once
        g.send("!dup dup-check")
        g.expect(r"Echo: dup-check")
        self.assertFalse(any("dup-check" in line for line in g.quiet(1.5)))

        # rapid messages inside the debounce window become one turn
        g.send("part one")
        g.send("part two")
        g.expect(r"bot: Echo: part one")
        g.expect(r"^part two$")

        # disallowed chats are rejected without a reply
        g.send("@stranger hi")
        self.assertEqual(g.quiet(1.5), [])
        self.assertTrue(any(e.get("event") == "chat_rejected" for e in g.logs()))

        # malformed IPC from a child is dropped; the system keeps working
        g.send("!raw {not json")
        g.send("still alive")
        g.expect(r"Echo: still alive")
        self.assertTrue(any(e.get("event") == "ipc_malformed" for e in g.logs()))

        # separate chats progress independently; a stuck turn times out
        g.send("@other __slow__")
        time.sleep(0.5)
        g.send("fast one")
        g.expect(r"\[sim:me\] bot: Echo: fast one", timeout=2.5)
        g.expect(r"\[sim:other\] bot: (Working on it|Sorry, that took too long)", timeout=6)

        # one chat never overlaps turns: a message during a turn is queued, then answered
        g.send("__slow__")
        time.sleep(0.6)
        g.send("queued after slow")
        g.expect(r"\[sim:me\] bot: Sorry, that took too long", timeout=6)
        g.expect(r"\[sim:me\] bot: Echo: queued after slow", timeout=5)

        # cancellation releases the chat immediately
        g.send("__slow__")
        time.sleep(0.6)
        g.send("/cancel")
        g.expect(r"\[sim:me\] bot: Cancelled\.")
        g.send("after cancel")
        g.expect(r"Echo: after cancel")

        # read tool
        g.send("what time is it?")
        g.expect(r"bot: Here's what I found: \w+day")

        # approval gate: proposal, then things that must NOT approve
        g.send("note: buy milk")
        g.expect(r"once you approve")
        code = g.expect(r"approve ([A-Z0-9]{6})").group(1)
        g.send("yes")  # unrelated yes (not a reply, no code)
        g.expect(r"bot: Echo: yes")
        g.send("approve ZZZZZZ")  # wrong code
        g.expect(r"No pending action matches")
        g.send(f"@other approve {code}")  # right code, wrong chat
        g.expect(r"\[sim:other\] bot: No pending action matches")
        g.send("^yes")  # reply to a message that is not the prompt
        g.expect(r"bot: Echo: yes")
        g.send("what did i save about milk")
        g.expect(r"Here's what I found:")
        self.assertFalse(any("note: buy milk" in line for line in g.quiet(0.5)))
        # explicit matching approval executes exactly once
        g.send(f"approve {code}")
        g.expect(r"\[sim:me\] bot: Saved your note\.")
        g.send(f"approve {code}")
        g.expect(r"No pending action matches")
        g.send("what did i save about milk")
        g.expect(r"note: buy milk")

        # reply-to-prompt approval, and denial
        g.send("note: call mom")
        g.expect(r"approve [A-Z0-9]{6}")
        time.sleep(0.3)  # let the prompt's delivery status bind its message id
        g.send("^yes")
        g.expect(r"Saved your note\.")
        g.send("note: never mind")
        deny_code = g.expect(r"approve ([A-Z0-9]{6})").group(1)
        g.send(f"deny {deny_code}")
        g.expect(r"Okay, cancelled\. Nothing was done\.")

        # media: validated path, described to the worker, cleaned up after the turn
        f = self.tmp / "photo.png"
        f.write_bytes(b"\x89PNG fake")
        g.send(f"!media {f} look at this")
        g.expect(r"\[attachment: image/png")
        time.sleep(0.5)
        media_dir = self.tmp / "data" / "media"
        self.assertEqual(list(media_dir.iterdir()), [], "media not cleaned up")

        # worker crash mid-turn: chat is told, worker restarts, chat keeps working
        g.send("__crash__")
        g.expect(r"The assistant restarted while working on that")
        g.wait_log(lambda e: e.get("event") == "child_ready" and e.get("child") == "worker", count=2)
        g.send("after crash")
        g.expect(r"Echo: after crash")

        # bridge crash: restarts, replies flow again
        g.send("!crash")
        g.wait_log(lambda e: e.get("event") == "child_ready" and e.get("child") == "bridge", count=2)
        g.send("after bridge crash")
        g.expect(r"Echo: after bridge crash")

        # leave an approval pending across the gateway restart
        g.send("note: across restart")
        self.pending_code = g.expect(r"approve ([A-Z0-9]{6})").group(1)

        # typing indicator is off for every chat at the end
        last = {}
        for e in g.logs():
            if e.get("event") == "presence_set":
                last[e["chat"]] = e["state"]
        self.assertTrue(last and all(s == "paused" for s in last.values()), last)
        # message content never reaches the logs
        text = g.stderr_path.read_text(encoding="utf-8", errors="replace")
        for secret in ("buy milk", "call mom", "after crash", "look at this"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
