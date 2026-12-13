import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from clawcore_worker import protocol
from clawcore_worker.agent import Worker
from clawcore_worker.config import WorkerConfig
from clawcore_worker.memory import Memory
from clawcore_worker.providers import FakeProvider, ProviderError, Reply, ToolCall
from clawcore_worker.router import DeterministicRouter
from clawcore_worker.tools import BUILTINS, ApprovalError, ProposalBook, Registry, digest, validate


class FakeTransport:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.sent = []

    def send(self, env):
        self.sent.append(env)

    def of(self, kind):
        return [e for e in self.sent if e["type"] == kind]


class ProtocolTests(unittest.TestCase):
    def test_roundtrip_and_rejects(self):
        env = protocol.make("turn.request", "sim:me", {"turn_id": "t"})
        self.assertEqual(protocol.parse(json.dumps(env).encode()), env)
        bad = [
            b"nope",
            b"[]",
            b'{"version":2,"id":"a","type":"x","timestamp":"t","payload":{}}',
            b'{"version":1,"id":"","type":"x","timestamp":"t","payload":{}}',
            b'{"version":1,"id":"a","type":"x","timestamp":"t","payload":[]}',
        ]
        for b in bad:
            with self.assertRaises(protocol.ProtocolError):
                protocol.parse(b)

    def test_capped_reader(self):
        data = io.BytesIO(b"x" * (protocol.MAX_LINE * 2) + b"\nok\n")
        self.assertEqual(protocol.read_capped_line(data), b"")
        self.assertEqual(protocol.read_capped_line(data), b"ok\n")
        self.assertIsNone(protocol.read_capped_line(data))


class ToolTests(unittest.TestCase):
    def test_digest_matches_gateway_vector(self):
        # same vector as gateway/src/approval.rs digest_is_canonical
        self.assertEqual(
            digest("save_note", {"text": "milk é/\n", "n": 3}),
            "63f5dc2fb407207b56c374db961d4b386c8af6e4524656ef199997d2ff5ad75d",
        )

    def test_validation(self):
        t = BUILTINS["save_note"]
        self.assertEqual(validate(t, {"text": "hi"}), {"text": "hi"})
        for bad in [None, [], {}, {"text": ""}, {"text": 3}, {"text": "x" * 1001}, {"text": "a", "x": 1}]:
            with self.assertRaises(ValueError):
                validate(t, bad)

    def test_registry_default_deny(self):
        r = Registry(["get_time"])
        self.assertIsNone(r.get("save_note"))
        self.assertEqual([t.name for t in r.select(["save_note", "get_time"], 3)], ["get_time"])
        with self.assertRaises(ValueError):
            Registry(["shell"])

    def test_proposal_book_one_time_and_bound(self):
        book = ProposalBook(60)
        t = BUILTINS["save_note"]
        p = book.create("c1", t, {"text": "milk"})
        with self.assertRaises(ApprovalError):  # wrong chat consumes nothing usable
            book.take(p["proposal_id"], "c2", "save_note", {"text": "milk"}, p["digest"])
        p = book.create("c1", t, {"text": "milk"})
        with self.assertRaises(ApprovalError):  # changed payload
            book.take(p["proposal_id"], "c1", "save_note", {"text": "eggs"}, p["digest"])
        p = book.create("c1", t, {"text": "milk"})
        self.assertEqual(
            book.take(p["proposal_id"], "c1", "save_note", {"text": "milk"}, p["digest"]), {"text": "milk"}
        )
        with self.assertRaises(ApprovalError):  # duplicate
            book.take(p["proposal_id"], "c1", "save_note", {"text": "milk"}, p["digest"])
        expired = ProposalBook(-1)
        p = expired.create("c1", t, {"text": "milk"})
        with self.assertRaises(ApprovalError):
            expired.take(p["proposal_id"], "c1", "save_note", {"text": "milk"}, p["digest"])


class RouterTests(unittest.TestCase):
    def test_rules(self):
        r = DeterministicRouter()
        self.assertEqual(r.route("hi").tools, [])
        self.assertEqual(r.route("hi").name, "fast")
        self.assertIn("get_time", r.route("what time is it?").tools)
        self.assertIn("get_time", r.route("abhi kitne baje hain").tools)
        self.assertIn("save_note", r.route("note: buy milk").tools)
        self.assertIn("memory_search", r.route("what did i say about milk").tools)
        self.assertEqual(r.route("explain monads").name, "heavy")
        self.assertEqual(r.route("ok", has_media=True).name, "heavy")


class MemoryTests(unittest.TestCase):
    def test_scoped_escaped_search_and_recent_bounds(self):
        with tempfile.TemporaryDirectory() as d:
            m = Memory(Path(d) / "m.db")
            m.add_note("c1", "buy milk 100%")
            m.add_note("c2", "secret milk")
            self.assertEqual(m.search("c1", "milk"), ["note: buy milk 100%"])
            self.assertEqual(m.search("c1", "%"), ["note: buy milk 100%"])
            self.assertEqual(m.search("c1", "_"), [])
            for i in range(10):
                m.add_turn("c1", f"q{i}", f"a{i}")
            recent = m.recent("c1", 3, 10_000)
            self.assertEqual([x["content"] for x in recent], ["q7", "a7", "q8", "a8", "q9", "a9"])
            self.assertEqual(recent[0]["role"], "user")
            self.assertLessEqual(sum(len(x["content"]) for x in m.recent("c1", 8, 5)), 5)
            m.close()
            Memory(Path(d) / "m.db").close()  # reopen: migrations idempotent


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        base = Path(self.dir.name)
        (base / "media").mkdir()
        self.cfg = WorkerConfig(
            enabled_tools=["get_time", "memory_search", "save_note"], history_turns=2, progress_after_secs=60
        )
        self.t = FakeTransport()
        self.memory = Memory(base / "m.db")
        self.provider = FakeProvider()
        self.w = Worker(self.cfg, self.t, self.memory, self.provider, base / "media")

    async def asyncTearDown(self):
        self.memory.close()
        self.dir.cleanup()

    def notes(self, chat="c1"):
        return [h for h in self.memory.search(chat, "buy milk") if h.startswith("note:")]

    async def turn(self, text, chat="c1", media=None):
        msg = {"message_id": "m", "text": text}
        if media:
            msg["media"] = media
        await self.w.turn(chat, "t1", [msg])
        return self.t.of("turn.result")[-1]["payload"]

    async def test_no_tool_turn_sends_no_schemas(self):
        r = await self.turn("hello")
        self.assertEqual((r["status"], r["text"]), ("ok", "Echo: hello"))
        self.assertEqual(self.provider.calls[-1]["tools"], [])

    async def test_read_tool_runs_and_is_timed(self):
        r = await self.turn("what time is it")
        self.assertTrue(r["text"].startswith("Here's what I found:"))
        self.assertEqual(r["metrics"]["tools"], ["get_time"])
        self.assertEqual([t["name"] for t in self.provider.calls[0]["tools"]], ["get_time"])

    async def test_write_becomes_proposal_and_never_runs_in_turn(self):
        r = await self.turn("note: buy milk")
        self.assertEqual(r["proposal"]["tool"], "save_note")
        self.assertEqual(self.notes(), [])  # not executed
        p = r["proposal"]
        good = {
            "proposal_id": p["proposal_id"],
            "tool": "save_note",
            "args": p["args"],
            "digest": p["digest"],
        }
        await self.w.execute("c2", good)  # wrong chat
        self.assertFalse(self.t.of("tool.result")[-1]["payload"]["ok"])
        self.assertEqual(self.notes(), [])

    async def test_execute_once_with_exact_payload(self):
        p = (await self.turn("note: buy milk"))["proposal"]
        tampered = {
            "proposal_id": p["proposal_id"],
            "tool": "save_note",
            "args": {"text": "rm -rf"},
            "digest": p["digest"],
        }
        await self.w.execute("c1", tampered)
        self.assertFalse(self.t.of("tool.result")[-1]["payload"]["ok"])
        p = (await self.turn("note: buy milk"))["proposal"]
        good = {
            "proposal_id": p["proposal_id"],
            "tool": "save_note",
            "args": p["args"],
            "digest": p["digest"],
        }
        await self.w.execute("c1", good)
        self.assertTrue(self.t.of("tool.result")[-1]["payload"]["ok"])
        await self.w.execute("c1", good)  # duplicate
        self.assertFalse(self.t.of("tool.result")[-1]["payload"]["ok"])
        self.assertEqual(self.notes(), ["note: buy milk"])  # executed exactly once

    async def test_unselected_or_invalid_tool_calls_are_refused(self):
        class Rogue(FakeProvider):
            async def complete(self, model, effort, system, messages, tools):
                if isinstance(messages[-1]["content"], list):
                    return Reply("; ".join(b["content"] for b in messages[-1]["content"]))
                return Reply("", [ToolCall("a", "save_note", {"text": "x"}), ToolCall("b", "shell", {})], [])

        self.w.provider = Rogue()
        r = await self.turn("hello")  # router selected no tools
        self.assertNotIn("proposal", r)
        self.assertIn("not available", r["text"])

    async def test_provider_error_is_user_facing(self):
        r = await self.turn("__error__")
        self.assertEqual(r["status"], "error")
        self.assertIn("unavailable", r["text"])

    async def test_cancel(self):
        task = asyncio.create_task(self.w.turn("c1", "t9", [{"text": "__slow__"}]))
        await asyncio.sleep(0.05)
        task.cancel()
        await task
        self.assertEqual(self.t.of("turn.result")[-1]["payload"]["status"], "cancelled")

    async def test_media_outside_dir_rejected(self):
        await self.turn("look", media={"path": str(Path(self.dir.name) / "m.db"), "mime": "image/png"})
        self.assertIn("[attachment rejected]", self.provider.calls[-1]["messages"][-1]["content"])

    async def test_summary_is_bounded_and_background(self):
        self.cfg.summary_chars = 50
        for i in range(8):
            await self.turn(f"message number {i}")
        await asyncio.gather(*self.w.background.values())
        summary, upto = self.memory.summary("c1")
        self.assertTrue(0 < len(summary) <= 50 and upto > 0)
        await self.turn("next")
        self.assertIn("Summary of earlier conversation", self.provider.calls[-1]["system"])
        self.assertLessEqual(len(self.provider.calls[-1]["messages"]), 2 * 2 + 1)

    async def test_logs_have_no_message_content(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            await self.turn("my secret password is hunter2")
            await self.turn("__error__ hunter2")
        self.assertNotIn("hunter2", err.getvalue())
        self.assertIn("turn_done", err.getvalue())


if __name__ == "__main__":
    unittest.main()


_ = ProviderError  # imported for readers: provider errors carry user-safe text


class SecretStoreTests(unittest.TestCase):
    def test_key_source_precedence(self):
        from unittest import mock

        from clawcore_worker import secretstore as s

        with (
            mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant-env"}),
            mock.patch.object(s, "get") as get,
        ):
            self.assertEqual(s.anthropic_key(), ("sk-ant-env", "environment"))
            get.assert_not_called()
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            with mock.patch.object(s, "get", return_value="sk-ant-stored"):
                self.assertEqual(s.anthropic_key(), ("sk-ant-stored", "credential_store"))
            with mock.patch.object(s, "get", side_effect=s.SecretStoreError("x")):
                self.assertEqual(s.anthropic_key(), (None, "profile"))  # fail to the SDK's own lookup
            with mock.patch.object(s, "get", return_value=None):
                self.assertEqual(s.anthropic_key(), (None, "profile"))
