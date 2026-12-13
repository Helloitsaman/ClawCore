"""UI tests. Logic and Tk screens use fakes; the integration test drives the
real gateway in simulator mode (no WhatsApp account, no API key)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from clawcore_ui import core

HERE = Path(__file__).parent
FAKE = HERE / "fake_gateway.py"
FAKE_KEY = "sk-ant-api03-" + "x" * 40


def fake_launcher(mode="ok"):
    def launch(args):
        assert args[1:3] == ["run", "--control"], args
        return subprocess.Popen(
            [sys.executable, str(FAKE), mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    return launch


def drain(q: queue.Queue, until, timeout=10.0) -> list:
    got, end = [], time.time() + timeout
    while time.time() < end:
        try:
            got.append(q.get(timeout=0.1))
        except queue.Empty:
            continue
        if until(got):
            return got
    raise AssertionError(f"timed out; events: {got}")


class ConfigTests(unittest.TestCase):
    def test_dump_round_trips_and_escapes(self):
        data = {"gateway": {"a": 'q"uote\\back', "n": 5, "f": 1.5, "b": True, "l": ["x", "ü"]}}
        self.assertEqual(tomllib.loads(core.toml_dump(data)), data)
        with self.assertRaises(ValueError):
            core.toml_dump({"top": 1})

    def test_build_preserves_existing_and_switches_mode(self):
        existing = {"worker": {"history_turns": 3, "provider": "fake"}, "gateway": {"debounce_ms": 900}}
        wa = core.build_config("whatsapp", ["wa:15551234567@s.whatsapp.net"], existing)
        self.assertEqual(wa["worker"]["history_turns"], 3)
        self.assertEqual(wa["gateway"]["debounce_ms"], 900)
        self.assertEqual((wa["bridge"]["adapter"], wa["worker"]["provider"]), ("whatsapp", "anthropic"))
        sim = core.build_config("simulator", ["sim:me"], wa)
        self.assertEqual((sim["bridge"]["adapter"], sim["gateway"]["data_dir"]), ("sim", "../.data/sim-ui"))
        back = core.build_config("whatsapp", ["wa:15551234567@s.whatsapp.net"], sim)
        self.assertEqual(back["gateway"]["data_dir"], "")  # leaves the simulator's data dir
        self.assertNotIn("sk-ant", core.toml_dump(back))

    def test_chat_ids(self):
        ok = ["sim:me", "wa:15551234567@s.whatsapp.net", "wa:120363-1234@g.us"]
        for c in ok:
            self.assertIsNone(core.chat_problem(c, "whatsapp" if c.startswith("wa") else "simulator"), c)
        for c in ["15551234567", "wa:+1555@s.whatsapp.net", "wa:abc@s.whatsapp.net", "sim:", "sim:a b", ""]:
            self.assertIsNotNone(core.chat_problem(c, "whatsapp"), c)
        self.assertIsNotNone(core.chat_problem("sim:me", "whatsapp"))
        self.assertIsNotNone(core.chat_problem("wa:15551234567@s.whatsapp.net", "simulator"))

    def test_secret_shaped_config_is_refused_before_writing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "clawcore.toml"
            ok, msg = core.save_config(f'[worker]\nnote = "{FAKE_KEY}"\n', path)
            self.assertFalse(ok)
            self.assertIn("API key", msg)
            self.assertFalse(path.exists())

    def test_scrub(self):
        self.assertEqual(core.scrub(f"x {FAKE_KEY} y"), "x [redacted] y")


@unittest.skipUnless(core.GATEWAY.exists() and core.BRIDGE.exists(), "gateway/bridge not built")
class ValidateWithCliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "clawcore.toml"

    def tearDown(self):
        self.dir.cleanup()

    def cfg(self, chats):
        data = core.build_config("simulator", chats)
        data["gateway"]["data_dir"] = str(Path(self.dir.name) / "data")
        data["bridge"]["command"] = [str(core.BRIDGE)]
        data["worker"]["command"] = [sys.executable, "-m", "clawcore_worker"]
        data["worker"]["cwd"] = str(core.ROOT / "worker")
        return data

    def test_invalid_config_is_not_saved(self):
        ok, msg = core.save_config(self.cfg([]), self.path)
        self.assertFalse(ok)
        self.assertIn("allowed_chats", msg)
        self.assertFalse(self.path.exists())

    def test_worker_section_is_validated_too(self):
        data = self.cfg(["sim:me"])
        data["worker"]["enabled_tools"] = ["get_time", "shell"]
        ok, msg = core.save_config(data, self.path)
        self.assertFalse(ok)
        self.assertIn("shell", msg)

    def test_valid_save_keeps_backup(self):
        self.assertTrue(core.save_config(self.cfg(["sim:me"]), self.path)[0])
        self.assertTrue(core.save_config(self.cfg(["sim:me", "sim:other"]), self.path)[0])
        self.assertIn("sim:other", self.path.read_text())
        self.assertNotIn("sim:other", self.path.with_suffix(".toml.bak").read_text())
        self.assertEqual(list(Path(self.dir.name).glob(".*candidate*")), [])


class WizardTests(unittest.TestCase):
    def test_simulator_path_skips_account_steps(self):
        w = core.WizardState()
        w.move(1)
        self.assertEqual(w.step, "mode")
        self.assertIsNotNone(w.blocker())
        w.set_mode("simulator")
        self.assertIsNone(w.blocker())
        w.move(1)
        self.assertEqual(w.step, "chats")
        self.assertEqual(w.chats, ["sim:me"])
        w.move(1)
        self.assertEqual(w.step, "review")
        self.assertIsNone(w.finish_problem())

    def test_whatsapp_requires_pairing_and_valid_chats(self):
        w = core.WizardState(step="whatsapp")
        w.set_mode("whatsapp")
        self.assertIn("Link", w.blocker())
        self.assertIn("not linked", w.finish_problem())
        w.paired, w.account = True, "wa:15551234567@s.whatsapp.net"
        self.assertEqual(w.chats, [])  # the reported account is never added by itself
        self.assertIn("at least one", w.finish_problem())
        w.chats = ["sim:me"]
        self.assertIn("real chat IDs", w.finish_problem())
        w.chats = [w.account]
        self.assertIsNone(w.finish_problem())

    def test_resume_after_close(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            core.WizardState(step="chats", mode="simulator", chats=["sim:me"]).save(p)
            w = core.WizardState.load(p)
            self.assertEqual((w.step, w.mode, w.completed), ("chats", "simulator", False))
            p.write_text("{broken")
            self.assertEqual(core.WizardState.load(p).step, "welcome")

    def test_mode_change_uncompletes(self):
        w = core.WizardState(mode="simulator", completed=True, chats=["sim:me"])
        w.set_mode("whatsapp")
        self.assertFalse(w.completed)
        self.assertEqual(w.chats, [])


class DaemonFakeTests(unittest.TestCase):
    def test_lifecycle_events_and_log_scrubbing(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "g.log"
            dm = core.Daemon(Path(d) / "c.toml", launcher=fake_launcher(), log_path=log)
            self.assertTrue(dm.start())
            self.assertFalse(dm.start())  # one child at a time
            drain(dm.events, lambda g: any(k == "status" for k, _ in g))
            self.assertEqual(dm.status["children"]["worker"]["state"], "Up")
            self.assertTrue(dm.say("hello"))
            got = drain(dm.events, lambda g: any(k == "sim.outbound" for k, _ in g))
            self.assertIn(("sim.outbound", {"chat_id": "sim:me", "text": "Echo: hello"}), got)
            self.assertEqual(dm.stop(), 0)
            drain(dm.events, lambda g: any(k == "exit" for k, _ in g))
            self.assertFalse(dm.running)
            self.assertFalse(dm.say("after stop"))
            text = log.read_text()
            self.assertIn("gateway_shutdown", text)
            self.assertNotIn("SHOULDNOTAPPEAR", text)

    def test_start_failure_is_reported_in_plain_language(self):
        with tempfile.TemporaryDirectory() as d:
            dm = core.Daemon(Path(d) / "c.toml", launcher=fake_launcher("locked"), log_path=Path(d) / "g.log")
            dm.start()
            got = drain(dm.events, lambda g: any(k == "exit" for k, _ in g))
            self.assertEqual(got[-1], ("exit", {"code": 1}))
            self.assertIn("already running", dm.last_error)


class SecretTests(unittest.TestCase):
    def test_key_is_sent_over_stdin_never_argv(self):
        with mock.patch.object(core.subprocess, "run") as run, mock.patch.object(core, "VENV_PY", Path(sys.executable)):
            run.return_value = subprocess.CompletedProcess([], 0, '{"ok": true, "source": "entered"}', "")
            self.assertTrue(core.check_key(FAKE_KEY, ["claude-opus-5-5"])["ok"])
            args, kwargs = run.call_args
            self.assertNotIn(FAKE_KEY, " ".join(args[0]))
            self.assertEqual(kwargs["input"], FAKE_KEY + "\n")

    def test_key_shape(self):
        s = core.secretstore
        self.assertIsNone(s.looks_like_key(FAKE_KEY))
        for bad in ["", "abc", "sk-ant-short", FAKE_KEY + " extra"]:
            self.assertIsNotNone(s.looks_like_key(bad))

    @unittest.skipUnless(core.secretstore.available(), "no OS secret store")
    def test_credential_manager_round_trip(self):
        s, name = core.secretstore, "ClawCore:ui-test-key"
        s.delete(name)
        self.assertIsNone(s.get(name))
        s.put(FAKE_KEY, name)
        self.assertEqual(s.get(name), FAKE_KEY)
        s.put(FAKE_KEY + "2", name)  # replace
        self.assertEqual(s.get(name), FAKE_KEY + "2")
        self.assertTrue(s.delete(name))
        self.assertFalse(s.delete(name))

    def test_diagnostics_bundle_has_no_secrets_or_chat_ids(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, log = Path(d) / "c.toml", Path(d) / "g.log"
            data = core.build_config("whatsapp", ["wa:15551234567@s.whatsapp.net"])
            cfg.write_text(core.toml_dump(data))
            log.write_text(json.dumps({"event": "x", "detail": FAKE_KEY}) + "\n")
            with mock.patch.object(core, "run_cli", return_value=(0, "gateway: not running")):
                files = core.diagnostics(cfg, log)
            dest = Path(d) / "b.zip"
            core.write_bundle(files, dest)
            with zipfile.ZipFile(dest) as z:
                blob = "".join(z.read(n).decode() for n in z.namelist())
            self.assertNotIn(FAKE_KEY, blob)
            self.assertNotIn("15551234567", blob)
            self.assertIn("wa:<hidden>", blob)


@unittest.skipUnless(core.GATEWAY.exists() and core.BRIDGE.exists(), "gateway/bridge not built")
class SimulatorIntegrationTests(unittest.TestCase):
    """The real gateway, Go sim bridge and Python worker, driven like the UI does."""

    def test_control_channel_round_trip_and_allowlist(self):
        with tempfile.TemporaryDirectory() as d:
            data = core.build_config("simulator", ["sim:me"])
            data["gateway"].update(data_dir=str(Path(d) / "data"), debounce_ms=200, debounce_max_ms=1000)
            data["bridge"]["command"] = [str(core.BRIDGE)]
            data["worker"].update(command=[sys.executable, "-m", "clawcore_worker"], cwd=str(core.ROOT / "worker"))
            cfg = Path(d) / "clawcore.toml"
            ok, msg = core.save_config(data, cfg)
            self.assertTrue(ok, msg)
            dm = core.Daemon(cfg, log_path=Path(d) / "g.log")
            dm.start()
            try:
                drain(
                    dm.events,
                    lambda g: (
                        dm.status.get("children", {}).get("worker", {}).get("state") == "Up"
                        and dm.status["children"]["bridge"]["state"] == "Up"
                    ),
                    timeout=30,
                )
                dm.say("@stranger hi")  # not allowlisted: rejected, no reply
                dm.say("hello from the ui")
                got = drain(dm.events, lambda g: any(k == "sim.outbound" for k, _ in g), timeout=20)
                outs = [p for k, p in got if k == "sim.outbound"]
                self.assertEqual(outs, [{"chat_id": "sim:me", "text": "Echo: hello from the ui"}])
                self.assertTrue(any(k == "log" and p.get("event") == "chat_rejected" for k, p in got))
                self.assertEqual(dm.status["link"], {"state": "simulator"})
            finally:
                self.assertEqual(dm.stop(), 0)
            self.assertNotIn("hello from the ui", (Path(d) / "g.log").read_text())


# ---------------------------------------------------------------- Tk screens

try:
    import tkinter as tk

    tk.Tk().destroy()
    HAVE_TK = True
except Exception:  # no display / no Tk
    HAVE_TK = False


class FakeStore:
    SecretStoreError = core.secretstore.SecretStoreError
    looks_like_key = staticmethod(core.secretstore.looks_like_key)

    def __init__(self):
        self.value = None

    def available(self):
        return True

    def put(self, v, name=None):
        self.value = v

    def get(self, name=None):
        return self.value

    def delete(self, name=None):
        gone, self.value = self.value is not None, None
        return gone


class FakeDaemon:
    def __init__(self):
        self.events, self.status, self.last_error = queue.Queue(), {}, ""
        self.running, self.log_path, self.calls = False, Path(tempfile.gettempdir()) / "x.log", []

    def start(self):
        self.calls.append("start")
        self.running = True

    def stop(self):
        self.calls.append("stop")
        self.running = False

    def say(self, line):
        self.calls.append(("say", line))
        return self.running


@unittest.skipUnless(HAVE_TK, "Tk not available")
class ScreenTests(unittest.TestCase):
    def setUp(self):
        from clawcore_ui import app

        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.saved, self.asked, self.checked = [], [], []
        self.answer = True
        test = self

        class Svc(app.Services):
            config = d / "clawcore.toml"
            store = FakeStore()
            prerequisites = staticmethod(lambda: [core.Prereq("Python 3.11+", True, "3.x", "", "worker")])

            def load_config(self):
                return core.load_config(self.config)

            def save_config(self, data):
                test.saved.append(data)
                self.config.write_text(core.toml_dump(data))
                return True, "config ok"

            def list_tools(self):
                return [
                    {"name": "get_time", "kind": "read", "description": "time"},
                    {"name": "save_note", "kind": "write", "description": "note"},
                ]

            def check_key(self, key, models):
                test.checked.append((key, models))
                return {"ok": True}

            def key_status(self):
                return "stored" if self.store.value else "none"

            def ask(self, title, text):
                test.asked.append(title)
                return test.answer

            def pairing(self, path):
                test.pair_cfg = path
                assert path.exists() and "allowed_chats" in path.read_text()
                return core.Pairing(
                    path,
                    launcher=lambda args: subprocess.Popen(
                        [sys.executable, str(HERE / "fake_pair.py"), test.pair_mode],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    ),
                )

            def info(self, title, text):
                test.asked.append(title)

        self.svc = Svc()
        self.daemon = FakeDaemon()
        os.environ["CLAWCORE_REDUCED_MOTION"] = "1"
        self.app = app.App(services=self.svc, daemon=self.daemon, state_path=d / "state.json")
        self.app.report_callback_exception = lambda *e: (_ for _ in ()).throw(e[1])
        self.pump()

    def tearDown(self):
        self.app.destroy()
        self.dir.cleanup()

    def pump(self, secs=0.3):
        end = time.time() + secs
        while time.time() < end:
            self.app.update()
            time.sleep(0.02)

    def find(self, text, kind="TButton", root=None):
        stack = [root or self.app]
        while stack:
            w = stack.pop()
            stack += w.winfo_children()
            if w.winfo_class() == kind and str(w.cget("text")) == text:
                return w
        raise AssertionError(f"no {kind} {text!r}")

    def click(self, text):
        self.find(text).invoke()
        self.pump()

    def test_setup_navigation_and_validation(self):
        self.assertEqual(self.app.screen, "setup")
        self.assertEqual(self.app.wiz.step, "welcome")
        self.click("Next")
        self.assertEqual(self.app.wiz.step, "mode")
        self.click("Next")  # no mode chosen
        self.assertEqual(self.app.wiz.step, "mode")
        self.assertIn("Choose", self.app.wiz_err.cget("text"))
        self.find("Simulator", "TRadiobutton").invoke()
        self.click("Next")
        self.assertEqual(self.app.wiz.step, "chats")
        self.click("Next")
        self.assertEqual(self.app.wiz.step, "review")
        self.click("Back")
        self.assertEqual(self.app.wiz.step, "chats")
        self.click("Next")
        self.click("Save and validate")
        self.pump()
        self.assertTrue(self.app.wiz.completed)
        self.assertEqual(self.saved[-1]["bridge"]["adapter"], "sim")
        self.assertEqual(self.saved[-1]["gateway"]["allowed_chats"], ["sim:me"])
        self.click("Start ClawCore")
        self.assertEqual(self.daemon.calls, ["start"])
        self.assertEqual(self.app.screen, "home")

    def test_allowlist_editor_rejects_bad_ids(self):
        self.app.wiz.set_mode("simulator")
        self.app.wiz.step = "chats"
        self.app.show("setup")
        self.app.chat_entry.insert(0, "15551234567")
        self.click("Add")
        self.assertIn("look like", self.app.chat_err.cget("text"))
        self.assertEqual(self.app.wiz.chats, ["sim:me"])
        self.assertEqual(self.app.chat_entry.get(), "15551234567")  # kept so it can be corrected
        self.app.chat_entry.delete(0, "end")
        self.app.chat_entry.insert(0, "sim:bob")
        self.click("Add")
        self.assertEqual(self.app.wiz.chats, ["sim:me", "sim:bob"])

    def test_paired_account_needs_explicit_confirmation(self):
        w = self.app.wiz
        w.set_mode("whatsapp")
        w.paired, w.account, w.step = True, "wa:15551234567@s.whatsapp.net", "chats"
        self.app.show("setup")
        self.assertEqual(w.chats, [])
        self.answer = False
        self.click("Allow my own chat…")
        self.assertEqual(w.chats, [])
        self.answer = True
        self.click("Allow my own chat…")
        self.assertEqual(w.chats, [w.account])

    def test_key_entry_is_masked_and_saved_only_to_the_store(self):
        self.app.wiz.set_mode("whatsapp")
        self.app.wiz.step = "provider"
        self.app.show("setup")
        entry = self.app.key_entry
        self.assertEqual(entry.cget("show"), "•")
        entry.insert(0, "not-a-key")
        self.click("Save key")
        self.assertIsNone(self.svc.store.value)
        entry.delete(0, "end")
        entry.insert(0, FAKE_KEY)
        self.click("Check key")  # no consent yet: nothing is sent
        self.assertEqual(self.checked, [])
        self.click("Save key")
        self.assertEqual(self.svc.store.value, FAKE_KEY)
        self.assertEqual(entry.get(), "")  # cleared after saving
        self.assertFalse(any(FAKE_KEY in json.dumps(s) for s in self.saved))
        self.click("Remove stored key")
        self.assertIsNone(self.svc.store.value)

    def test_tools_screen_cannot_enable_unregistered_and_confirms_writes(self):
        self.svc.config.write_text(core.toml_dump(core.build_config("simulator", ["sim:me"])))
        self.app.show("tools")
        self.pump(0.5)
        self.assertEqual(set(self.app.tool_vars), {"get_time", "save_note"})
        self.answer = False
        self.find("save_note", "TCheckbutton").invoke()
        self.assertFalse(self.app.tool_vars["save_note"].get())
        self.answer = True
        self.find("save_note", "TCheckbutton").invoke()
        self.assertTrue(self.app.tool_vars["save_note"].get())
        self.click("Save")
        self.pump()
        self.assertEqual(self.saved[-1]["worker"]["enabled_tools"], ["get_time", "save_note"])

    def test_home_lifecycle_and_stop_confirmation(self):
        self.svc.config.write_text(core.toml_dump(core.build_config("simulator", ["sim:me"])))
        self.app.show("home")
        self.click("Start")
        self.assertTrue(self.daemon.running)
        self.daemon.status = {"active_turns": 1, "children": {}}
        self.answer = False
        self.click("Stop")
        self.assertTrue(self.daemon.running)  # declined: still running
        self.answer = True
        self.click("Stop")
        self.pump()
        self.assertFalse(self.daemon.running)

    def test_simulator_screen_sends_through_daemon(self):
        self.svc.config.write_text(core.toml_dump(core.build_config("simulator", ["sim:me", "sim:other"])))
        self.daemon.running = True
        self.app.show("simulator")
        self.daemon.events.put(("sim.outbound", {"chat_id": "sim:me", "text": "Echo: hi"}))
        self.pump()
        self.assertIn("Echo: hi", self.app.sim_text.get("1.0", "end"))

    def wait_pairing(self):
        end = time.time() + 10
        while self.app.pairing is not None and time.time() < end:
            self.pump(0.1)
        self.assertIsNone(self.app.pairing)

    def test_pairing_shows_qr_and_records_account(self):
        self.app.wiz.set_mode("whatsapp")
        self.app.wiz.step = "whatsapp"
        self.app.show("setup")
        self.pair_mode = "ok"
        self.click("Link WhatsApp")
        self.wait_pairing()
        self.assertTrue(self.app.wiz.paired)
        self.assertEqual(self.app.wiz.account, "wa:15551234567@s.whatsapp.net")
        self.assertEqual(self.app.wiz.chats, [])  # still needs explicit allowlisting
        self.assertFalse(self.pair_cfg.exists())  # throwaway pairing config removed
        self.click("Next")
        self.assertEqual(self.app.wiz.step, "chats")

    def test_relink_unlinks_first_and_needs_confirmation(self):
        w = self.app.wiz
        w.set_mode("whatsapp")
        w.paired, w.account, w.step = True, "wa:19998887777@s.whatsapp.net", "whatsapp"
        self.app.show("setup")
        self.pair_mode = "ok"
        calls = []
        self.svc.run_cli = lambda *a, **k: (calls.append(a), (0, "unlinked"))[1]
        self.answer = False
        self.click("Link a different account…")
        self.assertEqual(calls, [])
        self.answer = True
        self.click("Link a different account…")
        self.pump(0.3)
        self.wait_pairing()
        self.assertEqual(calls, [("unpair",)])
        self.assertEqual(w.account, "wa:15551234567@s.whatsapp.net")

    def test_failed_pairing_is_not_marked_linked(self):
        self.app.wiz.set_mode("whatsapp")
        self.app.wiz.step = "whatsapp"
        self.app.show("setup")
        self.pair_mode = "fail"
        self.click("Link WhatsApp")
        canvas = self.app.pair_view["canvas"]
        self.wait_pairing()
        self.assertFalse(self.app.wiz.paired)
        self.assertGreater(len(canvas.find_all()), 20)  # the QR was drawn
        self.assertIn("pair failed", self.app.pair_view["status"].cget("text"))
        self.click("Next")
        self.assertEqual(self.app.wiz.step, "whatsapp")

    def test_every_screen_renders(self):
        for cfg in (None, core.build_config("simulator", ["sim:me"])):
            if cfg:
                self.svc.config.write_text(core.toml_dump(cfg))
            for key, _ in self.app.SCREENS:
                self.app.show(key)
                self.pump(0.1)


if __name__ == "__main__":
    unittest.main()
