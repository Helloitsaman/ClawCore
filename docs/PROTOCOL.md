# ClawCore IPC protocol — v1

Transport: newline-delimited JSON over each child's **stdin/stdout**. The gateway
spawns both children and is the only peer of each; the bridge and worker never
talk to each other. **stdout carries protocol lines only**; every log line goes to
stderr (the gateway relays child stderr to its own). No process opens a network
listener. Unix domain sockets are a possible later transport; stdio is the
portable baseline, including on Windows.

## Envelope

```json
{"version":1,"id":"4f1c…","type":"message.inbound","timestamp":"2026-12-13T13:04:00.297Z","chat_id":"wa:15551234567@s.whatsapp.net","payload":{"message_id":"3EB0…","text":"hello"}}
```

| field | rule |
|---|---|
| `version` | integer, must equal `1`. Any other value: the line is rejected and logged (`ipc_malformed`). |
| `id` | 1–128 chars, unique per sender (UUID/random hex). Used for request correlation (`ref`). |
| `type` | 1–64 chars, `area.verb`. |
| `timestamp` | RFC 3339, informational only (ordering comes from the pipe). |
| `chat_id` | optional, 1–256 chars; present on every chat-scoped event. `sim:<name>` or `wa:<jid>`. |
| `payload` | JSON object (required to be an object; defaults to `{}`). |

Validation (identical in Rust, Go and Python):

- **Line cap 256 KiB.** Readers never buffer more; an over-long line is consumed and discarded.
- Malformed JSON, wrong version, bad field types: line dropped, `ipc_malformed` logged with the reason (never the content). The stream continues.
- **Unknown fields** are ignored (forward compatible).
- **Unknown `type`**: ignored and logged at debug. A future change that must not be ignored has to bump `version`.
- Payloads are validated by the receiver per type; invalid payloads are dropped and logged.
- **Raw media bytes never cross IPC.** Media is a file in the managed media directory, referenced by an access-checked path plus metadata.

## Event catalogue

### Bridge (Go) → Gateway (Rust)

| type | payload | notes |
|---|---|---|
| `bridge.ready` | `adapter` | readiness signal; must arrive within `ready_timeout_ms` |
| `bridge.status` | `state`: `pairing_required` \| `connected` \| `disconnected` \| `logged_out` \| `replaced` | operator-visible connection state |
| `message.inbound` | `message_id`, `sender`, `text`, `reply_to?`, `media?{path,mime,size}` | `message_id` is the provider's stable ID; gateway deduplicates on `(chat_id, message_id)` |
| `presence.typing` | `state`: `composing` \| `paused` | best-effort hint; may extend debounce up to the hard cap |
| `delivery.status` | `ref?`, `message_id?`, `status`: `sent` \| `failed` \| `delivered` \| `read`, `error?` | `ref` = envelope `id` of the `message.send` it answers |
| `sim.outbound` | `message_id`, `text`, `reply_to` | simulator only: what would have been sent |

Media handling: the brief's separate "media-ready" event is folded into
`message.inbound`. The bridge downloads media only for chats on the allowlist the
gateway passes at spawn (`--allow`), writes it as a random `0600` file in the
media dir, and the gateway re-validates the path (canonicalized, inside the media
dir, regular file) before anything else sees it.

### Gateway → Bridge

| type | payload | notes |
|---|---|---|
| `message.send` | `text`, `reply_to?` | answered by `delivery.status` with `ref` |
| `presence.set` | `state`: `composing` \| `paused` | sent at turn start, refreshed every 8 s, `paused` on every terminal state |
| `media.cleanup` | `path` | bridge deletes the file only if it resolves inside the media dir |
| `shutdown` | — | graceful stop |
| `sim.inject` | `chat_id`, `text`, `reply_to?`, `media_file?`, `duplicate?`, `typing?`, `raw?`, `crash?` | simulator console only; ignored by the WhatsApp adapter |

### Gateway → Worker (Python)

| type | payload | notes |
|---|---|---|
| `turn.request` | `turn_id`, `messages[]{message_id,sender,text,reply_to,media}` | one batch of debounced messages; at most one active turn per chat |
| `turn.cancel` | `turn_id` | worker cancels the task; the gateway has already released the chat |
| `tool.execute` | `proposal_id`, `tool`, `args`, `digest` | the one-time authorization; sent only after a matching approval |
| `shutdown` | — | graceful stop |

### Worker → Gateway

| type | payload | notes |
|---|---|---|
| `worker.ready` | `provider`, `tools[]` | readiness signal |
| `turn.progress` | `turn_id`, `text` | sent if a turn runs longer than `progress_after_secs`; the gateway forwards the first one |
| `turn.result` | `turn_id`, `status`: `ok` \| `error` \| `cancelled`, `text`, `proposal?`, `metrics{route,model_ms,tool_ms,tools}` | `proposal` = `{proposal_id, tool, args, digest, preview}` — the brief's "tool proposal" |
| `tool.result` | `proposal_id`, `ok`, `text` | outcome of an approved execution |

## Correlation, ordering, backpressure

- `turn_id` correlates turn events; results for a turn that is no longer active (cancelled, timed out, worker restarted) are ignored.
- `ref` correlates `delivery.status` with `message.send` (used to bind an approval prompt to its provider message ID).
- Each pipe is ordered. The bridge sends through one ordered queue, so replies to a chat keep their order.
- Every outbound queue is bounded (256). The gateway never blocks on a child: a full queue or a down child makes the send fail immediately, and the chat gets an explicit "busy/restarting" reply instead of a hang.

## Lifecycle

1. **Spawn**: piped stdin/stdout/stderr, `kill_on_drop`. Children get paths and policy via CLI flags.
2. **Readiness**: the child must emit `bridge.ready` / `worker.ready` within `ready_timeout_ms`; otherwise it is killed and counted as a failed start. Events before readiness are still processed.
3. **Run**: lines are pumped both ways.
4. **Graceful shutdown**: gateway sends `shutdown`, closes stdin, waits 5 s, then kills.
5. **Exit on EOF**: children exit when stdin closes. This prevents orphans even if the gateway is killed hard.
6. **Restart**: on exit the child's queue is drained (no stale requests reach the new process), active turns fail fast with a user-visible message, and the child restarts after exponential backoff (1 s, 2 s, 4 s … cap 30 s). More than `max_restarts` exits within `restart_window_secs` open the circuit: state `Failed`, error logged, no more restarts until the gateway is restarted.

## Digest (approval binding)

`sha256(canonical_json({"tool": tool, "args": args}))`, where canonical JSON means
sorted keys, no whitespace and UTF-8 without `\u` escaping of non-ASCII. Rust
(`serde_json`) and Python (`json.dumps(sort_keys=True, separators=(",",":"),
ensure_ascii=False)`) share a test vector. Tool args are restricted to strings and
integers, so float formatting differences cannot arise.

## Control channel (UI ↔ gateway)

`clawcore run --control` replaces the human simulator console with NDJSON on the gateway's own stdin/stdout. Only the parent process that started the gateway (the desktop UI) holds these pipes; nothing listens on a socket or named pipe. stderr keeps the normal JSON logs.

Parent → gateway (stdin), one JSON object per line:

| type | fields | effect |
|---|---|---|
| `console` | `line` | the same input as the simulator console (`hello`, `@other hi`, `^yes`, `approve CODE`, …); sim adapter only, else `control.error` |
| `shutdown` | | graceful shutdown (EOF does the same) |

Invalid lines are logged (`control_invalid`) and ignored. There is no command to approve, allowlist or run tools: approvals only come from chat messages through the normal gate.

Gateway → parent (stdout), envelopes `{version:1, type, timestamp, payload}`:

| type | payload |
|---|---|
| `status` | the `status.json` content, sent every second: `children.{bridge,worker}.{state,restarts,pid}`, `chats`, `active_turns`, `link.{state,account}` |
| `sim.outbound` | `chat_id`, `text`: a simulator reply (shown in the UI's chat window, never logged) |
| `control.error` | `message` |

`link.state` is the last `bridge.status` state (`connected`, `disconnected`, `pairing_required`, `logged_out`, `replaced`), or `simulator`. `account` is the linked account's own chat ID, reported by the bridge on `connected`.

## Pairing events (`clawcore pair --json`)

The gateway runs the bridge with `--pair --events` and inherits stdio, so these come from the bridge on stdout:

| type | payload |
|---|---|
| `pair.qr` | `rows` (QR modules as strings of `1`/`0`; the UI adds the quiet zone), `timeout_secs` |
| `pair.syncing` | linked; first sync in progress |
| `pair.linked` | `account`: the linked account's chat ID |
| `pair.failed` | `reason` |

In events mode, the bridge does not print the QR code to stderr, so the short-lived pairing code never reaches a log.
