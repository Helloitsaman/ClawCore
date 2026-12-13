# Desktop UI

A local control panel for setting up and running ClawCore: a first-run wizard, a built-in simulator chat, WhatsApp linking, API-key storage, tool settings, status, and diagnostics. It is a separate layer: the gateway, bridge, worker and CLI work the same with or without it.

## Run it (development checkout)

```
python scripts/dev.py ui          # or: cd ui && python -m clawcore_ui
```

It needs Python 3.11+ with Tkinter (included in the python.org Windows installer). It uses no third-party packages. If ClawCore is not built yet, the Setup screen shows what is missing and offers a **Build ClawCore** button. The button runs `scripts/dev.py build`, and only when you click it.

## Screens

| Screen | What it does |
|---|---|
| Setup | Resumable wizard. Steps: welcome and prerequisites → mode (Simulator, or WhatsApp + AI) → AI provider and key → link WhatsApp → allowed chats → review. The review step writes the config and validates it. Setup is marked complete only after `clawcore check-config` passes; in WhatsApp mode it also requires a completed pairing. |
| Home | Gateway, bridge and worker state, restart counts, provider/model route and the last problem in plain language. Start, Stop, Restart and Open logs. Stopping asks first when a reply is in progress; restarting asks first while WhatsApp is connected. When everything is up, it shows the "All systems ready" trophy. |
| Simulator | A chat window for the simulator: pick a `sim:` chat, send, and see replies. "Reply to last ClawCore message" lets you answer an approval prompt the same way a WhatsApp reply would. |
| WhatsApp | Link state and the linked account's chat ID. Link, link a different account (unlinks first), and unlink, each with confirmation. Shows the allowed chats. |
| Provider | Choose Anthropic, OpenAI, OpenRouter, Gemini, Groq, DeepSeek, or a custom OpenAI-compatible endpoint; fetch available models; store a separate masked key per provider. |
| Tools | Lists the tools the worker has registered, marked READ or WRITE. Only these can be enabled; turning on a WRITE tool asks for confirmation. Approvals still happen in the chat. |
| Activity | Recent events in plain language, the status/latency report (`clawcore status`), and the logs folder. Diagnostics export shows a preview of the whole bundle before saving anything. |
| Settings | Allowed chats, debounce, timeouts, retention, log level; database backup; an advanced raw-config editor. |

## How the UI talks to the daemon

The UI never opens a socket, named pipe or port. When you click Start, it launches `clawcore run --control --config config/clawcore.toml` as its own child process:

- **stdin** carries NDJSON control commands: `{"type":"console","line":...}` (simulator input) and `{"type":"shutdown"}`. EOF also means shutdown.
- **stdout** carries NDJSON events: `status` (every second), `sim.outbound`, `control.error`.
- **stderr** carries the gateway's normal JSON logs. The UI keeps these in `.data/ui/gateway.log`, re-scrubbing anything that looks like an API key.

Only the parent holds those pipe handles, so no other process can send commands. Closing the window stops ClawCore after asking, and the children exit on stdin EOF anyway. If ClawCore was started from a terminal instead, the UI's Start reports "another clawcore is already running"; the data-dir lock prevents two instances.

Other operations use the existing CLI as one-shot commands:

| Operation | Command |
|---|---|
| validate | `check-config`, which now also runs the worker's own `--check-config` |
| status report | `status` |
| backup | `backup` |
| link WhatsApp | `pair --json` |
| unlink WhatsApp | `unpair` |
| check the link | `link-status` |

`pair`, `unpair` and `link-status` take the same data-dir lock as `run`, so the WhatsApp session database is only ever opened by one bridge process. The protocol is in [PROTOCOL.md](PROTOCOL.md#control-channel-ui--gateway).

## Secrets

- Provider keys are typed into a masked field and stored per provider in Windows Credential Manager. Keys never go to TOML, logs, command arguments, or diagnostics.
- The key is never written to TOML, logs, diagnostics or process arguments. Saving a config that contains a key-shaped string is refused.
- Anthropic uses ANTHROPIC_API_KEY, then its Windows Credential Manager entry, then an ant auth login profile. OpenAI-compatible profiles use CLAWCORE_API_KEY, then a per-provider Credential Manager entry.
- Fetch models is an explicit, opt-in action. It sends the key only to the selected provider's configured models endpoint.
- On platforms without a supported store (macOS and Linux for now), use the provider's environment variable as described by the Provider screen.

## What the UI cannot do

- **Approve actions.** Approvals stay in the chat (WhatsApp or the simulator), bound to proposal, chat, payload digest and expiry by the gateway.
- **Enable unregistered tools.** It can only enable tools the worker reports, and the worker rejects any other name anyway.
- **Allow chats on its own.** It never adds a chat to the allowlist by itself. The account reported by pairing is offered, but it is added only after you confirm.

## Tests

`python -m unittest discover -s tests -t .` in `ui/` (also part of `scripts/dev.py test`) covers:

- **Config:** writing, preserving unknown keys, validation through the real `check-config`, backups, and refusal of key-shaped strings.
- **Wizard:** navigation, resume after closing, and the rule that setup is never complete without validation or pairing.
- **Allowlist:** chat-ID checks, and explicit confirmation before the paired account is added.
- **Secrets:** masking, and that the key reaches only the store and stdin. On Windows, a round trip through the real Credential Manager.
- **Daemon:** lifecycle with a fake gateway, plus start-failure reporting.
- **Pairing:** a fake pairing run that draws a QR code; a failed run; relink.
- **Diagnostics:** the bundle contains no key and no chat IDs.
- **Integration:** the real gateway, Go simulator bridge and Python worker through the control channel. It checks the echo reply, that a non-allowlisted chat is rejected, and that message text stays out of the log.

## Not yet done

- **Packaging:** no installer and no auto-start. It runs from a dev checkout, and its files live in `.data/ui/`.
- **Secret stores on other platforms:** macOS Keychain and Linux Secret Service are not supported yet.
- **Screen readers:** keyboard use works (Tab order, a visible yellow focus ring, Enter to send or add), but Tk exposes little to screen readers.
- **Live WhatsApp pairing:** tested only with a fake pairing process. Linking a real phone has to be done by you.
