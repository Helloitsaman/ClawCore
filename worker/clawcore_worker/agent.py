"""Persistent asyncio worker: turn loop, bounded tool loop, approved execution,
background summaries. One task per turn; the gateway guarantees at most one
active turn per chat."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from .config import WorkerConfig
from .memory import Memory
from .protocol import Transport, log, make
from .providers import Provider, ProviderError
from .router import DeterministicRouter
from .tools import WRITE, ApprovalError, ProposalBook, Registry, ToolContext, validate


class Worker:
    def __init__(
        self, cfg: WorkerConfig, transport: Transport, memory: Memory, provider: Provider, media_dir: Path
    ):
        self.cfg, self.t, self.memory, self.provider = cfg, transport, memory, provider
        self.media_dir = media_dir.resolve()
        self.registry = Registry(cfg.enabled_tools)
        self.router = DeterministicRouter()
        self.book = ProposalBook(cfg.proposal_ttl_secs)
        self.turns: dict[str, asyncio.Task] = {}
        self.background: dict[str, asyncio.Task] = {}

    async def run(self) -> None:
        self.t.send(
            make(
                "worker.ready", payload={"provider": self.cfg.provider, "tools": sorted(self.registry.tools)}
            )
        )
        while (env := await self.t.queue.get()) is not None:
            kind, p, chat = env["type"], env["payload"], env.get("chat_id")
            if (
                kind == "turn.request"
                and chat
                and isinstance(p.get("turn_id"), str)
                and isinstance(p.get("messages"), list)
            ):
                task = asyncio.create_task(self.turn(chat, p["turn_id"], p["messages"]))
                self.turns[p["turn_id"]] = task
                task.add_done_callback(lambda _t, tid=p["turn_id"]: self.turns.pop(tid, None))
            elif kind == "turn.cancel":
                if task := self.turns.get(p.get("turn_id", "")):
                    task.cancel()
            elif kind == "tool.execute" and chat:
                asyncio.create_task(self.execute(chat, p))
            elif kind == "shutdown":
                log("info", "shutdown_requested")
                break
            elif kind in ("turn.request", "tool.execute"):
                log("warn", "ipc_invalid_payload", type=kind)
            else:
                log("debug", "ipc_unknown_type", type=kind)
        for task in [*self.turns.values(), *self.background.values()]:
            task.cancel()
        await asyncio.gather(*self.turns.values(), *self.background.values(), return_exceptions=True)

    # --- turns ---------------------------------------------------------------

    async def turn(self, chat: str, turn_id: str, messages: list) -> None:
        metrics = {"route": "unknown", "model_ms": 0, "tool_ms": 0, "tools": []}
        progress = asyncio.create_task(self._progress_later(chat, turn_id))
        proposal = None
        status = "ok"
        try:
            text, proposal = await self._run_turn(chat, messages, metrics)
        except asyncio.CancelledError:
            self.t.send(
                make(
                    "turn.result",
                    chat,
                    {"turn_id": turn_id, "status": "cancelled", "text": "", "metrics": metrics},
                )
            )
            log("info", "turn_cancelled", route=metrics["route"])
            return
        except ProviderError as e:
            status, text = "error", e.user_message
        except Exception as e:  # never leak content; type only
            log("error", "turn_failed", error_type=type(e).__name__)
            status, text = "error", "Sorry, something went wrong on my side. Please try again."
        finally:
            progress.cancel()
        payload = {"turn_id": turn_id, "status": status, "text": text, "metrics": metrics}
        if proposal:
            payload["proposal"] = proposal
        self.t.send(make("turn.result", chat, payload))
        log("info", "turn_done", status=status, **{k: v for k, v in metrics.items()})
        if status == "ok":
            self._summarize_later(chat)

    async def _progress_later(self, chat: str, turn_id: str) -> None:
        await asyncio.sleep(self.cfg.progress_after_secs)
        self.t.send(make("turn.progress", chat, {"turn_id": turn_id, "text": "Working on it…"}))

    def _media_note(self, media: dict) -> str:
        try:
            p = Path(str(media.get("path", ""))).resolve()
            ok = p.is_relative_to(self.media_dir) and p.is_file()
        except (OSError, ValueError):
            ok = False
        if not ok:
            return "[attachment rejected]"
        kb = int(media.get("size") or 0) // 1024
        # shortcut: attachments are described, not processed; vision/transcription is a later milestone
        return f"[attachment: {media.get('mime') or 'unknown type'}, {kb} KB; contents not available to you]"

    async def _run_turn(self, chat: str, messages: list, metrics: dict) -> tuple[str, dict | None]:
        parts, has_media = [], False
        for m in messages:
            if not isinstance(m, dict):
                continue
            text = str(m.get("text") or "")[:16000]
            if isinstance(m.get("media"), dict):
                has_media = True
                text = (text + "\n" + self._media_note(m["media"])).strip()
            if text:
                parts.append(text)
        user_text = "\n".join(parts) or "(empty message)"

        route = self.router.route(user_text, has_media)
        metrics["route"] = route.name
        tools = self.registry.select(route.tools, self.cfg.max_tools_per_turn)
        schemas = [t.schema() for t in tools]
        by_name = {t.name: t for t in tools}
        model, effort = (
            (self.cfg.heavy_model, self.cfg.heavy_effort)
            if route.name == "heavy"
            else (self.cfg.fast_model, self.cfg.fast_effort)
        )

        summary, _ = self.memory.summary(chat)
        system = self.cfg.system_prompt + (
            f"\n\nSummary of earlier conversation:\n{summary}" if summary else ""
        )
        convo = self.memory.recent(chat, self.cfg.history_turns, self.cfg.history_chars)
        convo.append({"role": "user", "content": user_text})
        ctx = ToolContext(chat, self.memory)

        final, proposal = None, None
        for _ in range(self.cfg.max_tool_iterations):
            t0 = time.monotonic()
            try:
                reply = await asyncio.wait_for(
                    self.provider.complete(model, effort, system, convo, schemas), self.cfg.model_timeout_secs
                )
            except TimeoutError:
                raise ProviderError("The model took too long to answer. Please try again.") from None
            finally:
                metrics["model_ms"] += int((time.monotonic() - t0) * 1000)
            if not reply.tool_calls:
                final = reply.text
                break
            convo.append({"role": "assistant", "content": reply.content})
            results = []
            for call in reply.tool_calls:
                tool = by_name.get(call.name)  # only tools selected for this turn
                if tool is None:
                    results.append(_err(call.id, f"tool {call.name!r} is not available"))
                    continue
                try:
                    args = validate(tool, call.input)
                except ValueError as e:
                    results.append(_err(call.id, str(e)))
                    continue
                if tool.kind == WRITE:
                    proposal = self.book.create(chat, tool, args)
                    final = reply.text.strip() or "I can do that once you approve."
                    break
                t0 = time.monotonic()
                try:
                    out = await asyncio.wait_for(tool.run(ctx, args), self.cfg.tool_timeout_secs)
                    results.append({"type": "tool_result", "tool_use_id": call.id, "content": out[:4000]})
                except TimeoutError:
                    results.append(_err(call.id, "tool timed out"))
                except Exception as e:
                    log("warn", "tool_failed", tool=tool.name, error_type=type(e).__name__)
                    results.append(_err(call.id, "tool failed"))
                metrics["tool_ms"] += int((time.monotonic() - t0) * 1000)
                metrics["tools"].append(tool.name)
            if proposal:
                break
            convo.append({"role": "user", "content": results})
        if final is None:
            final = "I couldn't finish that within my tool-use limit. Could you narrow it down?"
        self.memory.add_turn(chat, user_text, final)
        return final, proposal

    # --- approved execution --------------------------------------------------

    async def execute(self, chat: str, p: dict) -> None:
        pid = str(p.get("proposal_id", ""))
        ok, text = False, ""
        try:
            tool = self.registry.get(str(p.get("tool", "")))
            if tool is None or tool.kind != WRITE:
                raise ApprovalError("not a registered write tool")
            args = self.book.take(pid, chat, tool.name, p.get("args"), str(p.get("digest", "")))
            text = await asyncio.wait_for(
                tool.run(ToolContext(chat, self.memory), args), self.cfg.tool_timeout_secs
            )
            ok = True
        except ApprovalError as e:
            log("warn", "execution_refused", reason=str(e))
            text = f"Not run: {e}."
        except TimeoutError:
            text = "The action timed out."
        except Exception as e:
            log("error", "execution_failed", error_type=type(e).__name__)
            text = "The action failed."
        self.t.send(make("tool.result", chat, {"proposal_id": pid, "ok": ok, "text": text}))

    # --- background summaries ------------------------------------------------

    def _summarize_later(self, chat: str) -> None:
        running = self.background.get(chat)
        if running and not running.done():
            return
        self.background[chat] = asyncio.create_task(self._summarize(chat))

    async def _summarize(self, chat: str) -> None:
        """Fold messages older than the recent window into the rolling summary.
        Bounded by a timeout; failure leaves the previous summary untouched."""
        try:
            summary, upto = self.memory.summary(chat)
            rows = self.memory.messages_after(chat, upto)
            keep = self.cfg.history_turns * 2
            if len(rows) <= keep + 4:
                return
            old = rows[:-keep]
            lines = [f"{role}: {text[:300]}" for _, role, text in old]
            new = await asyncio.wait_for(
                self.provider.summarize(summary, lines, self.cfg.summary_chars), self.cfg.summary_timeout_secs
            )
            if new:
                self.memory.set_summary(chat, new[: self.cfg.summary_chars], old[-1][0])
                log("info", "summary_updated", folded=len(old))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log("warn", "summary_failed", error_type=type(e).__name__)


def _err(tool_use_id: str, msg: str) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": f"error: {msg}", "is_error": True}
