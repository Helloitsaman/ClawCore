"""AnthropicProvider against the real SDK with a mocked HTTP transport (offline).
Skipped unless the `anthropic` extra is installed (uv sync --extra anthropic)."""

import json
import unittest

try:
    import anthropic
    import httpx2
except ImportError:  # pragma: no cover
    anthropic = None

from clawcore_worker.config import WorkerConfig
from clawcore_worker.providers import AnthropicProvider, ProviderError


def message(content, stop="end_turn"):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


@unittest.skipIf(anthropic is None, "anthropic extra not installed")
class AnthropicProviderTests(unittest.IsolatedAsyncioTestCase):
    def provider(self, status, body, cfg=None):
        self.requests = []

        def handler(request):
            self.requests.append(json.loads(request.content))
            return httpx2.Response(status, json=body)

        p = AnthropicProvider(cfg or WorkerConfig(provider="anthropic"))
        p.client = anthropic.AsyncAnthropic(
            api_key="test-key",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        return p

    async def test_text_reply_without_tools_sends_no_tool_schemas(self):
        p = self.provider(200, message([{"type": "text", "text": "hi there"}]))
        r = await p.complete("claude-opus-5-5", "low", "sys", [{"role": "user", "content": "hi"}], [])
        self.assertEqual((r.text, r.tool_calls), ("hi there", []))
        req = self.requests[0]
        self.assertNotIn("tools", req)
        self.assertEqual(req["output_config"], {"effort": "low"})
        self.assertEqual(req["fallbacks"], "default")

    async def test_tool_use_parsed(self):
        body = message([{"type": "tool_use", "id": "tu_1", "name": "get_time", "input": {}}], stop="tool_use")
        p = self.provider(200, body)
        r = await p.complete("m", "low", "s", [{"role": "user", "content": "time?"}], [{"name": "get_time"}])
        self.assertEqual((r.tool_calls[0].id, r.tool_calls[0].name), ("tu_1", "get_time"))
        self.assertEqual(self.requests[0]["tools"], [{"name": "get_time"}])

    async def test_refusal_and_errors_are_user_safe(self):
        p = self.provider(200, message([], stop="refusal"))
        r = await p.complete("m", "low", "s", [{"role": "user", "content": "x"}], [])
        self.assertIn("can't help", r.text)
        for status, needle in [(401, "credentials"), (429, "rate-limited"), (500, "provider had an error")]:
            p = self.provider(status, {"type": "error", "error": {"type": "x", "message": "boom"}})
            with self.assertRaises(ProviderError) as ctx:
                await p.complete("m", "low", "s", [{"role": "user", "content": "x"}], [])
            self.assertIn(needle, ctx.exception.user_message)
            self.assertNotIn("boom", ctx.exception.user_message)

    async def test_fallback_can_be_disabled(self):
        p = self.provider(
            200, message([{"type": "text", "text": "ok"}]), WorkerConfig(refusal_fallback=False)
        )
        await p.complete("claude-haiku-5-5", "low", "s", [{"role": "user", "content": "x"}], [])
        self.assertNotIn("fallbacks", self.requests[0])


if __name__ == "__main__":
    unittest.main()
