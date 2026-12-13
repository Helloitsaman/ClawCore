# ClawCore

A personal assistant daemon for WhatsApp, built as three supervised processes:

```
           stdin/stdout NDJSON                 stdin/stdout NDJSON
 ┌──────────────────┐       ┌───────────────────────────────┐       ┌──────────────────────┐
 │ bridge (Go)      │◄─────►│ gateway (Rust/Tokio)          │◄─────►│ worker (Python)      │
 │ whatsmeow | sim  │       │ supervisor · chat actors ·    │       │ asyncio turn loop ·  │
 │ owns session DB  │       │ allowlist · dedup · approvals │       │ LLM · tools · memory │
 │                  │       │ owns gateway.db               │       │ owns memory.db       │
 └──────────────────┘       └───────────────────────────────┘       └──────────────────────┘
```

- **No network listeners.** stdout is protocol-only; logs are JSON on stderr ([protocol](docs/PROTOCOL.md)).
- **Each SQLite database has one owning process.**
- **Safety defaults:**
  - default-deny tool registry;
  - read-only tools by default;
  - no shell;
  - writes need an approval bound to the exact proposal, chat, payload digest and expiry, and fail closed on restart.
- **Desktop UI** for setup and control: [docs/UI.md](docs/UI.md).
- Decisions and threat model: [docs/DECISIONS.md](docs/DECISIONS.md). Phase-by-phase status: [docs/CHECKLIST.md](docs/CHECKLIST.md). Operating it: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Prerequisites

| tool | min version | why |
|---|---|---|
| Rust (cargo) | 1.89 | gateway; needs a C compiler for bundled SQLite (MSVC Build Tools on Windows) |
| Go | 1.26 | bridge (pure Go, no cgo) |
| Python | 3.11 | worker and desktop UI (stdlib only; the UI needs Tkinter, included in the python.org installer) |
| uv | any recent | ruff lint/format; the optional `anthropic` extra |

All of these must be on `PATH` (`~/.cargo/bin` is also searched).

## Quick start: desktop UI

```
python scripts/dev.py ui
```

This opens the ClawCore control panel. The setup wizard checks prerequisites (with a **Build ClawCore** button), lets you choose Simulator or WhatsApp + AI, stores the API key in Windows Credential Manager, links WhatsApp by QR code, and sets the allowed chats. Home then gives you Start/Stop/Restart and live status. The **Simulator** screen is a chat window that needs no account or key. The UI controls ClawCore through the gateway's own stdin/stdout and never opens a network port. Details: [docs/UI.md](docs/UI.md).

## Quick start: terminal simulator (no account, no API key)

```
python scripts/dev.py run
```

This builds the gateway and bridge, then starts all three processes with `config/sim.toml` (fake model provider). Type at the prompt:

| input | effect |
|---|---|
| `hello` | normal message in chat `sim:me` → `Echo: hello` |
| `@other hi` | message in chat `sim:other` (`@stranger hi` is rejected: not allowlisted) |
| `what time is it` | read tool (`get_time`) |
| `note: buy milk` | mock **write** tool → approval prompt with a code |
| `approve ABC123` / `deny ABC123` | decide that proposal |
| `^yes` | reply to the last bot message (approves only if that message *is* the prompt) |
| `/cancel` | cancel the running turn, or the pending approval |
| `!media <file> caption` | send an attachment |
| `!dup text`, `!typing`, `!raw <line>`, `!crash` | test duplicate IDs, typing hint, malformed IPC, bridge crash |
| `__slow__`, `__error__`, `__crash__` | fake-provider fault injection (timeout, provider error, worker crash) |
| `/quit` | graceful shutdown |

## Development

```
python scripts/dev.py build   # gateway (cargo) + bridge (go -> bin/)
python scripts/dev.py check   # cargo fmt/clippy -D warnings, gofmt/go vet, ruff format/check
python scripts/dev.py test    # Rust, Go and Python unit tests, router eval, end-to-end simulator test
python scripts/dev.py fmt     # apply formatters
python scripts/dev.py ui      # desktop UI
python scripts/bench_sim.py   # local latency benchmark (fake provider)
```

`test` also runs the UI suite (`ui/tests`). Tests are deterministic and need no credentials. To include the mocked Anthropic SDK tests, run `uv sync --extra anthropic` in `worker/` first; `dev.py test` then uses `worker/.venv`.

## Real use: WhatsApp + Claude

The easiest path is the desktop UI's setup wizard. By hand:

1. Copy `config/clawcore.example.toml` to `config/clawcore.toml`.
2. Model access: run `ant auth login`, or set `ANTHROPIC_API_KEY` (or save the key in the UI, which uses Windows Credential Manager).
3. Install the SDK: `cd worker && uv sync --extra anthropic`, then point `worker.command` at `worker/.venv/...python` as the example shows.
4. Link WhatsApp with `gateway/target/debug/clawcore pair --config config/clawcore.toml`, then put the printed chat ID in `allowed_chats`.
5. Start with `clawcore run --config config/clawcore.toml`, and check it with `clawcore status --config config/clawcore.toml`. `clawcore unpair` unlinks the account.

The Provider screen supports Anthropic plus OpenAI-compatible services (OpenAI, OpenRouter, Gemini, Groq, DeepSeek, and custom endpoints). Select a service, enter its key, and use Fetch models to discover IDs available to that key. API keys are stored per service in Windows Credential Manager; a custom endpoint must implement OpenAI Chat Completions and /models. The default Anthropic models remain claude-opus-5-5.

> WhatsApp access goes through **whatsmeow, an unofficial client**, not the WhatsApp Business Platform. It can break when WhatsApp changes, and accounts using it may be restricted. Start with a test account; see the manual checklist in `docs/OPERATIONS.md`.

## Layout

```
gateway/   Rust: supervisor (child.rs), chat actors + routing (hub.rs), approvals (approval.rs, store.rs)
bridge/    Go: protocol, sim adapter, whatsmeow adapter, media helpers
worker/    Python: protocol, agent turn loop, providers, tools, memory, router; eval/ router dataset
ui/        Python/Tkinter desktop UI: core.py (logic, testable), app.py (screens), pixel.py (art)
config/    sim.toml (runnable), clawcore.example.toml (template, no secrets)
docs/      PROTOCOL, DECISIONS, CHECKLIST, OPERATIONS, UI
tests/e2e  full three-process simulator test
scripts/   dev.py, bench_sim.py
```

## Measured (not promised)

On a Ryzen 5 7520U (Windows 11, debug builds, fake provider), the gateway↔worker round trip is p50 3 ms / p95 4 ms. With the default 1.5 s debounce, latency is dominated by the debounce window, and real replies add model time. `clawcore status` reports p50/p95 per route from real traffic.
