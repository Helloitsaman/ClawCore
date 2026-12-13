# Acceptance checklist

Status: ✅ done and verified by an automated test · 🟡 implemented, needs manual or live verification · ⏳ deferred (by design) · ❌ not done.
"e2e" means `tests/e2e/test_e2e.py`: the real gateway, Go sim bridge and Python worker.

## Phase 0: audit and contracts
- ✅ Build/run path for each component: `scripts/dev.py build|test|run`; README.
- ✅ Protocol docs: `docs/PROTOCOL.md`. Example config without secrets: `config/clawcore.example.toml`, `config/sim.toml`.
- ✅ Decision log and threat assumptions: `docs/DECISIONS.md`.

## Phase 1: runnable local skeleton
- ✅ One command starts the services: `python scripts/dev.py run` (or `clawcore run`).
- ✅ A simulated inbound message reaches Python and returns through Rust (e2e).
- ✅ Malformed IPC fails safely: per-language unit tests plus e2e `!raw`.
- ✅ A child restart leaves no orphans and does not deadlock a chat. e2e covers worker and bridge crashes, and checks that all child PIDs are gone after shutdown. Children also exit on stdin EOF.

## Phase 2: WhatsApp bridge
- ✅ whatsmeow adapter behind the `Adapter` interface; the simulator remains the default.
- ✅ Explicit QR pairing (`clawcore pair`), session persisted in the bridge-owned DB, unpaired state reported (`pairing_required`) without crash-looping (smoke-tested).
- ✅ Inbound dedup by provider message ID (gateway, persistent; e2e `!dup`).
- ✅ Disallowed senders rejected (gateway allowlist, e2e). Media is downloaded only for allowlisted chats.
- ✅ Media paths validated and cleaned up: Go unit test (traversal/outside/dir), gateway canonical check, worker re-check, e2e cleanup check.
- 🟡 **A configured test account exchanges a text end-to-end, and restarts reuse the session.** This needs a real phone pairing by you; follow the manual checklist in `docs/OPERATIONS.md`.

## Phase 3: agent and safe core tools
- ✅ Persistent asyncio worker; provider abstraction (fake + Anthropic SDK); fast/heavy model and effort config; bounded tool loop; READ/WRITE registry with default deny.
- ✅ No-tool turns carry no tool schemas (worker test plus an SDK request-body test). Schemas are capped by `max_tools_per_turn`.
- ✅ Tool args are validated strictly; tools run with timeouts and are timed (`tool_ms`).
- ✅ Provider errors become useful user-facing messages (fake + mocked SDK 401/429/500, refusal).
- ✅ Secrets and content are absent from logs (worker test + e2e log scan).
- 🟡 Live Anthropic call is not exercised: it needs your credentials and costs money. Request shape is verified against SDK 2.20.0 with a mocked transport.

## Phase 4: chat UX and concurrency
- ✅ Per-chat serialization (actor), configurable debounce with a hard cap, typing extends it within the cap.
- ✅ Rapid messages merge into one turn; a message during a turn is queued and answered next (e2e).
- ✅ Separate chats progress independently (e2e: a slow chat does not block another).
- ✅ Cancellation and timeouts release the chat and stop typing (e2e: `/cancel`, turn timeout; final presence is `paused` for all chats).
- ✅ Composing presence with an 8 s refresh; progress acknowledgement after `progress_after_secs`.
- ✅ Metrics: debounce, queue wait, model, tool, worker and total latency per turn (`turn_finished` log, `turn_metrics` table, `clawcore status`).

## Phase 5: approval gate
- ✅ Reads run automatically; writes become proposals and never run in-turn (worker test).
- ✅ Each of these cannot execute (e2e + Rust/Python unit tests):
  - unrelated "yes";
  - reply to the wrong message;
  - wrong code;
  - wrong chat;
  - duplicate approval;
  - expired approval;
  - superseded proposal;
  - changed payload;
  - gateway restart.
- ✅ Recovery fails closed: pending → `cancelled_restart`, approved-without-result → `uncertain` (never re-run). The worker's proposal book is memory-only.

## Phase 6: memory and media
- ✅ Prompt contains only a bounded rolling summary plus the last N turns (char-capped) (worker test).
- ✅ Summaries run after a completed reply as a bounded background task, one per chat. A failure leaves the old summary; updates are transactional.
- ✅ Memory retrieval is explicit (`memory_search` tool, chat-scoped, LIKE-escaped).
- ✅ Media lifecycle and retention documented (`docs/OPERATIONS.md`).
- 🟡 Summary *quality* is not measured. Method to use: hold out 20 real conversations, ask 3 factual questions per conversation answerable only from the folded part, and score answer accuracy with the summary vs without it.
- ⏳ Voice transcription: a later milestone per the MVP definition (no provider interface yet).

## Phase 7: optional local router and extensions
- ✅ Versioned labeled set `worker/eval/router_v1.jsonl` (40 examples: follow-ups, Hinglish, tool/memory/heavy, attachments) and `eval_router.py`.
- ✅ Baseline comparison (measured, Ryzen 5 7520U):

  | router | route_acc | tools_exact | false_tool_need | per message |
  |---|---|---|---|---|
  | baseline (no tools, fast) | 0.70 | 0.55 | 0.00 | 2.1 µs |
  | deterministic rules | 0.97 | 0.82 | 0.09 | 23 µs |
- ✅ A router failure cannot bypass approval: the router only selects tools, and WRITE always needs bound approval.
- ⏳ ONNX classifier: not added. Adoption criteria: a licensed model plus data that beats the rules on a larger held-out set (≥ 300 examples). Document packaging size, CPU/RAM and load time, and keep the rules as fallback.
- ⏳ MCP stdio tools: not added. They must go through the same `Registry`, validation, timeout and approval path.

## Phase 8: packaging and operations
- ✅ Docs for install, config, pairing, upgrades, backup/restore, logs, diagnostics, uninstall (`docs/OPERATIONS.md`).
- ✅ Foreground mode; `clawcore status`, `check-config`, `backup`; single-instance lock.
- ✅ Clean-checkout simulator path: `python scripts/dev.py test` builds and runs everything with no credentials.
- ❌ Platform packaging (installer/service) is not done. Deliberately foreground-only for now, per the brief.

## Desktop UI (docs/UI.md)
- ✅ A new user can launch the UI, see missing prerequisites with fixes, and run the simulator with no account or key. Covered by UI tests, including the real-gateway integration test.
- ✅ Anthropic key: masked entry, saved only to Windows Credential Manager, status shown without the key, replace and remove, opt-in check over stdin. UI tests include a real Credential Manager round trip.
- ✅ No secret in config, logs, argv or diagnostics. Key-shaped config is refused; logs and bundles are scrubbed; the bundle masks chat IDs (UI tests).
- ✅ The resumable wizard never marks setup complete without `check-config` passing and, in WhatsApp mode, a completed pairing (UI tests).
- ✅ Allowlist edits are validated. The paired account is added only after explicit confirmation, and non-allowlisted chats are still rejected (UI integration test).
- ✅ The UI cannot approve actions or enable unregistered tools. WRITE tools need confirmation to enable (UI tests).
- ✅ Start, stop and restart reflect the real process state; start failures (e.g. another instance running) are reported in plain language. Fake and real lifecycle tests.
- ✅ Simulator and existing CLI keep working (`dev.py test`: e2e plus all unit suites).
- 🟡 **QR pairing with a real phone.** The flow is tested with a fake pairing process, and the bridge's QR matrix has a Go unit test. Scanning a real code needs your phone.
- ⏳ UI packaging, macOS/Linux secret stores, and a UI attaching to a background service.

## Measured service figures (simulator, fake provider, Ryzen 5 7520U, Windows 11, debug builds)
- Gateway-measured IPC + worker round trip: p50 3 ms, p95 4 ms.
- Console → reply wall clock with debounce 0: p50 15.5 ms, p95 20.7 ms.
- With the default 1.5 s debounce, end-to-end latency is dominated by the debounce window.
- Real-provider p50/p95 still has to be measured on a configured account (`clawcore status` reports it per route).
