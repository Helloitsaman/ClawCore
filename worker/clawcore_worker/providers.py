"""LLM provider interface plus a deterministic fake and the Anthropic provider."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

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
    """Claude via the official SDK. Credentials come from the environment
    (ANTHROPIC_API_KEY, or an `ant auth login` profile); never from config."""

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
        self.client = anthropic.AsyncAnthropic(timeout=cfg.model_timeout_secs, max_retries=1)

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
