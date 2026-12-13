# ClawCore — Claude Code Implementation Brief

## How to use this file

Place this file at the repository root or paste it into Claude Code as the implementation brief. Work through the phases in order. At the start, inspect the existing repository and report its current state; preserve useful work and adapt this plan to what is already present.

This brief converts the supplied architecture plan into build requirements. Treat its performance figures and model choices as hypotheses to measure, not acceptance guarantees. Do not build all proposed features in one pass.

## Goal

Build ClawCore, a personal assistant daemon with three separately supervised processes:

- A Rust/Tokio gateway that owns conversation orchestration, policy decisions, approval state, and gateway persistence.
- A Go sidecar using whatsmeow that owns the WhatsApp session and translates WhatsApp events to/from the local protocol.
- A persistent Python asyncio worker that owns LLM orchestration, memory, and registered tools.

The first useful release should receive a WhatsApp message, route it safely, produce a reply, and keep working after a child process restart. Add tools and advanced routing only after the end-to-end path is reliable.

## Architectural decisions

Keep the three-process design and exclusive ownership of each SQLite database. Use versioned NDJSON over child-process stdin/stdout as the first IPC transport. Do not open a network listener. Keep Unix domain sockets as a later transport option; stdio is the portable baseline, including for Windows development.

Use platform-aware application data and temporary directories. Do not hard-code Unix-only paths such as /tmp. Keep stdout reserved for protocol messages and send diagnostics to stderr.

Create provider interfaces for LLMs, messaging, and transcription. Load secrets from environment variables or an OS-backed secret store; never check credentials into the repository or include them in logs. The chosen model vendor, runtime targets, and account configuration are deployment decisions; keep them configurable.

Treat these as goals to benchmark rather than promises:

- Replies to simple messages should be fast. Measure end-to-end p50 and p95 latency on named hardware and distinguish local routing time from provider response time.
- A local router can avoid an API call, but any downstream hosted model may still incur latency and cost.
- ONNX inference latency and classification quality depend on hardware, tokenizer, model, and input length. Do not claim 10–25 ms or a 1-second reply until measured.

Start with deterministic routing rules and a replaceable router interface. Do not make fine-tuning, a particular DeBERTa/DistilBERT checkpoint, or a 30–65 MB model a prerequisite for the MVP. Add ONNX only after there is a documented evaluation set, a baseline, suitable model/data licenses, measured quality, and a fallback path.

## Safety and trust boundaries

WhatsApp integration through a third-party client library is not the same as an official WhatsApp Business integration. Keep live account pairing explicit and document the integration choice and its operational limits. Develop and verify the message flow with a simulated bridge before pairing a real account.

The Rust approval gate should be the only supported path by which a registered write tool is authorized. The worker first returns a proposed action with a validated payload and human-readable preview. Rust stores a one-time pending action bound to the chat, proposal ID, exact payload digest, and expiry. Only an explicit approval tied to that proposal can cause Rust to issue a one-time authorization for execution. Denial, cancellation, expiry, or a mismatched proposal must fail closed. An unrelated “yes” must never approve an action. Prefer a reply to the approval message or an explicit button when available.

This protocol prevents accidental worker execution, but processes running as the same OS user are not a strong security sandbox. If the threat model includes a compromised worker, do not claim that Rust alone can enforce policy while the worker holds unrestricted credentials. Keep write credentials narrow; for stronger isolation, move sensitive write operations behind a separately restricted broker or OS security boundary.

For v1:

- Default-deny tools not explicitly registered by policy.
- Start with read-only tools. Demonstrate the approval flow with a mock write action before enabling real external writes.
- Keep arbitrary shell execution disabled. If later added, use a restricted command allowlist and an OS sandbox; never pass model-generated text to a shell directly.
- Restrict file tools to configured roots, canonicalize paths, and reject traversal and symlink escapes.
- Authenticate/allowlist the intended WhatsApp sender or chat before accepting commands.
- Redact secrets and sensitive message content from logs. Define media retention and clean up expired files.
- Require every MCP tool to use the same registry, validation, timeout, and approval policy as native tools.

## IPC contract

Define the protocol before implementing business logic. Use one JSON object per line with a protocol version, message ID, event type, timestamp, and typed payload. Include a chat ID when relevant. Validate every message, cap line and payload sizes, reject unknown required versions, and define behavior for unknown optional event types.

Example envelope:

~~~json
{"version":1,"id":"unique-id","type":"message.inbound","timestamp":"RFC3339","chat_id":"chat-id","payload":{"message_id":"provider-id","text":"hello"}}
~~~

Document the event catalogue and ownership. At minimum cover:

- Inbound message, typing/presence, media-ready, and delivery status from Go to Rust.
- Send message, set presence, download/cleanup media, and shutdown from Rust to Go.
- Turn request, progress/ack, tool proposal, tool result, cancellation, and shutdown between Rust and Python.
- Approval request and one-time approved execution handoff between Rust and Python.

Use stable provider message IDs for deduplication. Define request correlation, cancellation, backpressure, malformed-line handling, child readiness, graceful shutdown, and restart behavior. Never send raw media bytes through IPC; pass a validated, access-controlled path and metadata.

## Conversation and process behavior

Model each chat as a serialized actor/state machine. Define message ordering, deduplication, debounce, active turn, pending approval, cancellation, and queued work explicitly. Do not rely on timing races or shared mutable global state.

Use a configurable debounce with a conservative default around 1.5 seconds and a hard upper bound. Typing signals may extend the window, but they are best-effort hints and must not hold a chat indefinitely. Send composing presence when work begins and refresh it during long tasks; stop it on completion, cancellation, or failure.

For the first release, support cancellation and queueing with clear rules. Defer model-based MERGE triage until basic ordering and cancellation are correct. If a new message arrives during a turn, do not silently discard it. A fast acknowledgement is appropriate for slow work; the fast path can reply directly.

Use explicit readiness checks, graceful shutdown, bounded exponential restart backoff, and a restart limit or circuit breaker with a clear error state. Apply timeouts to model calls, tools, IPC, and shutdown. Ensure cancellation releases per-chat locks and does not leave typing indicators active.

## Data ownership

Keep separate databases, each accessed only by its owning process:

- Go owns the whatsmeow session database.
- Rust owns gateway state and pending approvals; configure SQLite WAL mode and migrations.
- Python owns memory and rolling summaries.

Use transactions for state transitions. Add migrations, backups/restore guidance, and corruption handling. Do not treat WAL as encryption or as a backup. Persist only the data needed for operation and document retention.

## Phased build plan

### Phase 0 — Repository audit and contracts

Inspect the repository, toolchain availability, existing code, and platform. Record the actual current state. Create a short architecture decision log and define the versioned IPC schemas, configuration format, process lifecycle, and threat assumptions.

**Accept when:** the repository has a clear build/run path for each component, protocol docs, example configuration without secrets, and no unexplained architectural conflicts.

### Phase 1 — Runnable local skeleton

Create the Rust supervisor, Go bridge interface with a simulated adapter, and Python worker. Make all three communicate using versioned NDJSON over stdio. Add health/readiness, structured stderr logs, graceful shutdown, timeouts, and child restart behavior.

**Accept when:** one command starts the services, a simulated inbound message reaches Python and returns a reply through Rust, malformed IPC fails safely, and a child restart does not create an orphan process or deadlock a chat.

### Phase 2 — WhatsApp bridge

Implement the whatsmeow adapter behind the bridge interface. Add explicit QR pairing, session persistence, inbound deduplication, outgoing text, typing presence, and media download to a managed temporary directory. Keep the simulator available for development.

**Accept when:** a configured test account can exchange a text message end-to-end; restarts reuse the owned session database; disallowed senders are rejected; media paths are validated and cleaned up.

### Phase 3 — Agent and safe core tools

Implement the persistent asyncio turn loop, provider abstraction, fast/heavy model configuration, bounded tool loop, and tool registry. Start with a small set of read-only tools, such as time and scoped memory search. Keep tool schemas out of prompts when no tools are selected. Use deterministic selection first; cap the number and size of injected schemas.

**Accept when:** no-tool turns work without tool schemas, selected tools are validated and timed, provider errors return a useful user-facing failure, and secrets/content are absent from logs.

### Phase 4 — Chat UX and concurrency

Add per-chat serialization, configurable debounce, composing presence, progress acknowledgements, queueing, cancellation, and cleanup on every terminal state. Add metrics for debounce, queue wait, model, tool, and total latency.

**Accept when:** rapid messages are handled predictably, one chat cannot overlap turns accidentally, separate chats can progress independently, and cancellation/timeouts release all resources.

### Phase 5 — Approval gate

Implement typed READ/WRITE classification in the tool registry and a Rust-owned pending-approval state machine. Start with a mock write tool. Bind approval to the exact action, chat, proposal ID, payload digest, and TTL. Persist enough state to recover safely after a gateway restart; on uncertain recovery, cancel rather than execute.

**Accept when:** reads run automatically; writes never execute before explicit matching approval; unrelated “yes”, duplicate approvals, expired approvals, wrong-chat replies, changed payloads, and gateway restarts cannot cause execution.

### Phase 6 — Memory and media

Add Python-owned memory storage, rolling summaries, and on-demand recall. Run summarization after a completed reply as a bounded background task. Add voice transcription behind a provider interface only after the message/media lifecycle is stable. Measure summary quality and prevent background jobs from blocking foreground turns.

**Accept when:** prompts include only a bounded summary and recent turns; memory retrieval is explicit; failures do not corrupt the conversation; media cleanup and retention are documented.

### Phase 7 — Optional local router and extensions

Evaluate a local classifier against a labeled, versioned dataset containing short follow-ups, Hinglish/WhatsApp-style messages, tool/web/memory/code needs, and attachments. Compare it to deterministic rules and a simple baseline. Add ONNX Runtime only if quality and latency justify its operational cost. Keep thresholds configurable, confidence-aware, and fail-safe. Add MCP stdio support only after native tool policy is stable.

**Accept when:** benchmark results, data/model licenses, packaging size, CPU/RAM use, fallback behavior, and quality metrics are documented. A classifier failure must not bypass approval or cause a write tool to run.

### Phase 8 — Packaging and operations

Document install, configuration, pairing, upgrades, backup/restore, logs, diagnostics, and uninstall. Add platform-aware packaging and a single foreground/development mode before any auto-start service behavior. Provide a health/status command and clear recovery steps.

**Accept when:** a new developer can build and run the simulator path from a clean checkout using the documented commands, and operators can diagnose and recover from a failed child or database migration.

## Configuration and operational requirements

Provide a validated configuration file plus an example containing placeholders only. Include model/provider selection, timeouts, debounce limits, allowed sender/chat IDs, tool policies, data directories, media retention, and logging levels. Set safe defaults; fail startup with an actionable message for missing required settings.

Pin dependency versions using each ecosystem's lockfile. Document minimum supported Rust, Go, and Python versions based on actual dependencies. Keep model downloads and credential setup explicit; never silently fetch large model files during daemon startup.

## Verification expectations for the implementation

Add tests as each phase is implemented: protocol/schema tests, unit tests for state machines and approval policy, component tests with fake providers, and end-to-end tests using the simulated bridge. Add a small manual test checklist for real account pairing. Keep tests deterministic and avoid requiring live credentials in CI.

Track, rather than assume, these service measures:

- p50/p95 end-to-end latency by route and provider.
- Router accuracy, calibration, and false tool-need rate.
- Tool timeout/error rate and approval cancellation/expiry rate.
- Process restart count, queue depth, and database migration failures.
- Memory use and model load time on supported hardware.

## Working instructions for Claude Code

1. Begin with a repository audit and a concise implementation proposal grounded in the existing files.
2. Implement only the next incomplete phase, keeping each change buildable and documenting decisions.
3. Before adding a dependency, verify it is maintained, compatible with the pinned toolchain, and suitable for the target platforms.
4. Keep the simulator and fake providers usable throughout development.
5. Do not hard-code credentials, silently enable live external actions, or weaken approval policy to make a demo pass.
6. After each phase, run the relevant formatter, static checks, and tests; report exact commands and results.
7. Update the README and decision log when behavior or configuration changes.
8. If an unresolved product decision blocks safe implementation, present the concrete options and continue independent work.

## MVP definition

The MVP is complete when the simulator and a deliberately configured WhatsApp test account can exchange messages through the three supervised processes; the agent can answer with a configured model; per-chat sequencing, timeouts, cancellation, and restart recovery work; read-only tools are registered safely; and a mock write demonstrates a complete approval lifecycle. ONNX routing, real external write tools, broad shell access, MCP plugins, and voice transcription are later milestones.
