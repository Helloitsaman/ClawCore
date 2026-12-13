"""LLM provider interface plus a deterministic fake and the Anthropic provider."""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import secretstore
from .config import WorkerConfig
from .protocol import log


@dataclass
class ToolCall:
    id: str
    name: str
    input: Any


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    content: Any = None  # assistant content to append before tool results


class ProviderError(Exception):
    """Carries a message that is safe to show the user."""

    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


class Provider(Protocol):
    async def complete(
        self, model: str, effort: str, system: str, messages: list[dict], tools: list[dict]
    ) -> Reply: ...

    async def summarize(self, previous: str, lines: list[str], max_chars: int) -> str: ...


class FakeProvider:
    """Deterministic provider for the simulator and tests. Magic words:
    __crash__ (worker exits), __slow__ (sleeps 30s), __error__ (provider error)."""

    def __init__(self):
        self.calls: list[dict] = []  # recorded requests, for tests

    async def complete(self, model, effort, system, messages, tools):
        self.calls.append(
            {"model": model, "effort": effort, "system": system, "tools": tools, "messages": messages}
        )
        last = messages[-1]["content"]
        if isinstance(last, list):  # tool results came back
            results = "; ".join(str(b.get("content", "")) for b in last if isinstance(b, dict))
            return Reply(f"Here's what I found: {results}")
        if "__crash__" in last:
            os._exit(3)
        if "__slow__" in last:
            await asyncio.sleep(30)
        if "__error__" in last:
            raise ProviderError("The model provider is unavailable right now (simulated). Please try again.")
        names = {t["name"] for t in tools}
        if "save_note" in names:
            text = (
                re.sub(
                    r"^.*?\b(note( down)?|save( this| that| a note)?|remember that)\b[:\s]*",
                    "",
                    last,
                    count=1,
                    flags=re.I,
                ).strip()
                or last
            )
            return Reply(
                "I'll save that note once you approve.",
                [ToolCall("call_1", "save_note", {"text": text})],
                [{"type": "text", "text": "..."}],
            )
        if "memory_search" in names:
            words = re.findall(r"\w+", last)
            return Reply(
                "", [ToolCall("call_1", "memory_search", {"query": words[-1] if words else last})], []
            )
        if "get_time" in names:
            return Reply("", [ToolCall("call_1", "get_time", {})], [])
        return Reply(f"Echo: {last}")

    async def summarize(self, previous, lines, max_chars):
        joined = " | ".join(line[:80] for line in lines)
        return (f"{previous} | {joined}" if previous else joined)[-max_chars:]


class AnthropicProvider:
    """Claude via the official SDK. Credentials: ANTHROPIC_API_KEY, else the OS
    credential store (saved by the desktop UI), else an `ant auth login`
    profile. Never from config."""

    def __init__(self, cfg: WorkerConfig):
        try:
            import anthropic
        except ImportError:
            raise RuntimeError(
                "worker.provider = 'anthropic' needs the SDK: run `uv sync --extra anthropic` in worker/ "
                "and point worker.command at that environment (see README)"
            ) from None
        self.anthropic = anthropic
        self.cfg = cfg
        # the worker enforces its own per-call timeout; keep SDK retries small
        key, _ = secretstore.anthropic_key()
        opts = {"api_key": key} if key else {}
        self.client = anthropic.AsyncAnthropic(timeout=cfg.model_timeout_secs, max_retries=1, **opts)

    async def _create(self, **kwargs):
        a = self.anthropic
        try:
            if self.cfg.refusal_fallback:
                return await self.client.beta.messages.create(
                    **kwargs, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
                )
            return await self.client.messages.create(**kwargs)
        except a.AuthenticationError:
            log("error", "provider_auth_failed", hint="check ANTHROPIC_API_KEY or run `ant auth login`")
            raise ProviderError(
                "The assistant's model credentials are not working. The operator needs to fix them."
            ) from None
        except a.PermissionDeniedError:
            raise ProviderError("The assistant's model account isn't allowed to do that.") from None
        except a.NotFoundError:
            log("error", "provider_model_not_found", model=kwargs.get("model"))
            raise ProviderError(
                "The configured model isn't available. The operator needs to check the config."
            ) from None
        except a.RateLimitError:
            raise ProviderError(
                "The model is rate-limited right now. Please try again in a minute."
            ) from None
        except a.BadRequestError as e:
            log(
                "error",
                "provider_bad_request",
                status=e.status_code,
                request_id=getattr(e, "request_id", None),
            )
            raise ProviderError("The model couldn't process that request.") from None
        except a.APIStatusError as e:
            log("warn", "provider_status_error", status=e.status_code)
            raise ProviderError("The model provider had an error. Please try again shortly.") from None
        except a.APITimeoutError:
            raise ProviderError("The model took too long to answer. Please try again.") from None
        except a.APIConnectionError:
            raise ProviderError(
                "I can't reach the model provider right now. Please try again shortly."
            ) from None

    async def complete(self, model, effort, system, messages, tools):
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": self.cfg.max_output_tokens,
            "system": system,
            "messages": messages,
            "output_config": {"effort": effort},
        }
        if tools:  # no tool schemas at all on no-tool turns
            kwargs["tools"] = tools
        resp = await self._create(**kwargs)
        if resp.stop_reason == "refusal":
            return Reply("Sorry, I can't help with that one.")
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        calls = [ToolCall(b.id, b.name, b.input) for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "max_tokens" and not calls:
            text += " …(reply cut short)"
        return Reply(text, calls, resp.content)

    async def summarize(self, previous, lines, max_chars):
        prompt = (
            f"Update this running summary of a chat so it stays under {max_chars} characters. "
            "Keep durable facts, preferences, decisions and open tasks; drop small talk. "
            "Reply with the summary only.\n\n"
            f"Current summary:\n{previous or '(none)'}\n\nNew messages:\n" + "\n".join(lines)
        )
        resp = await self._create(
            model=self.cfg.fast_model,
            max_tokens=1024,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(b.text for b in resp.content if b.type == "text").strip()[:max_chars]


class OpenAICompatibleProvider:
    """Provider adapter for services implementing OpenAI Chat Completions."""

    def __init__(self, cfg: WorkerConfig):
        from urllib.parse import urlsplit

        self.cfg = cfg
        self.base_url = cfg.api_base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        local_http = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if (parsed.scheme != "https" and not local_http) or not parsed.netloc or parsed.username:
            raise RuntimeError("worker.api_base_url must use HTTPS, except for a local loopback endpoint")
        key, _ = secretstore.provider_key(cfg.api_profile)
        if not key:
            raise RuntimeError("No API key is configured for the selected provider profile")
        self.key = key

    def _request(self, path: str, payload: dict | None = None) -> dict:
        url = self.base_url + path
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=body,
            method="POST" if body is not None else "GET",
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.model_timeout_secs) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            status = e.code
            details = e.read(4096).decode("utf-8", errors="ignore").lower()
            e.close()
            if (
                status == 400
                and payload is not None
                and "max_tokens" in payload
                and "max_completion_tokens" in details
            ):
                compatible = dict(payload)
                compatible["max_completion_tokens"] = compatible.pop("max_tokens")
                return self._request(path, compatible)
            if status in (401, 403):
                raise ProviderError(
                    "The provider rejected this key or its access to the selected model."
                ) from None
            if status == 429:
                raise ProviderError(
                    "The model is rate-limited right now. Please try again in a minute."
                ) from None
            log("error", "provider_http_error", status=status, provider=self.cfg.api_profile)
            raise ProviderError(
                f"The provider rejected the request (HTTP {status}). Check the model and endpoint."
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ProviderError(
                "I can't reach the model provider right now. Check the endpoint and connection."
            ) from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ProviderError("The provider returned an invalid response.") from None

    @staticmethod
    def _messages(system: str, messages: list[dict]) -> list[dict]:
        result = [{"role": "system", "content": system}]
        for m in messages:
            role, content = m.get("role"), m.get("content")
            if role == "assistant" and isinstance(content, dict) and content.get("role") == "assistant":
                result.append(content)
            elif role == "user" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        result.append(
                            {
                                "role": "tool",
                                "tool_call_id": block.get("tool_use_id", ""),
                                "content": str(block.get("content", "")),
                            }
                        )
                    elif isinstance(block, dict) and block.get("type") == "text":
                        result.append({"role": "user", "content": str(block.get("text", ""))})
            else:
                result.append({"role": role, "content": content})
        return result

    async def complete(self, model, effort, system, messages, tools):
        import asyncio

        wire_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
            for t in tools
        ]
        payload = {
            "model": model,
            "messages": self._messages(system, messages),
            "max_tokens": self.cfg.max_output_tokens,
        }
        if wire_tools:
            payload["tools"] = wire_tools
        data = await asyncio.to_thread(self._request, "/chat/completions", payload)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError("The provider returned an unexpected response.") from None
        calls = []
        for item in message.get("tool_calls") or []:
            try:
                args = item["function"]["arguments"]
                calls.append(
                    ToolCall(
                        item["id"],
                        item["function"]["name"],
                        json.loads(args) if isinstance(args, str) else args,
                    )
                )
            except (KeyError, TypeError, json.JSONDecodeError):
                raise ProviderError("The provider returned invalid tool arguments.") from None
        content = message.get("content") or ""
        raw = {"role": "assistant", "content": content, "tool_calls": message.get("tool_calls") or []}
        return Reply(content if isinstance(content, str) else "", calls, raw)

    async def summarize(self, previous, lines, max_chars):
        prompt = (
            f"Update this running summary under {max_chars} characters. Keep durable facts and open tasks. "
            "Reply with the summary only.\n\n"
            f"Current summary:\n{previous or '(none)'}\n\nNew messages:\n" + "\n".join(lines)
        )
        reply = await self.complete(
            self.cfg.fast_model,
            self.cfg.fast_effort,
            "You summarize chat history accurately and concisely.",
            [{"role": "user", "content": prompt}],
            [],
        )
        return reply.text[:max_chars]
