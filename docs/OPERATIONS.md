# Operations

## Install

1. Prerequisites: Rust ≥ 1.89, Go ≥ 1.26, Python ≥ 3.11 and `uv`. A C compiler is needed for bundled SQLite in Rust (MSVC Build Tools on Windows, `cc` elsewhere). Go needs no cgo.
2. Build: `python scripts/dev.py build`. This produces `gateway/target/debug/clawcore` and `bin/clawcore-bridge`. Use `cargo build --release` for a release gateway and point to it directly.
3. Configure: `cp config/clawcore.example.toml config/clawcore.toml`, then edit `allowed_chats` and the worker command. `clawcore check-config` validates the file and prints the data dir.
4. Model credentials (anthropic provider): run `ant auth login`, or save a key with the desktop UI (Provider screen → Windows Credential Manager), or set `ANTHROPIC_API_KEY` in the environment that starts the gateway (it takes priority). Then run `uv sync --extra anthropic` in `worker/` and set `worker.command` to `worker/.venv/...python`. The config file never holds secrets.

## Run

The desktop UI (`python scripts/dev.py ui`, see [UI.md](UI.md)) can do all of this with buttons. From a terminal it runs in the foreground only (no service install yet):

```
clawcore run --config config/clawcore.toml
```

Ctrl+C stops it gracefully: `shutdown` goes to both children, they get 5 s, then they are killed. Logs are JSON on stderr; redirect with `2>> clawcore.log`.

## Pair WhatsApp (explicit, one time)

1. Set `bridge.adapter = "whatsapp"`.
2. Run `clawcore pair --config config/clawcore.toml`. A QR code prints to the terminal. Scan it in WhatsApp under **Settings → Linked devices → Link a device**.
3. The command prints your own chat ID (`wa:<number>@s.whatsapp.net`). Add it, and any other chat you want, to `gateway.allowed_chats`.
4. Start `clawcore run`. The session is stored in `<data_dir>/bridge/whatsmeow.db` and reused on restart.

To unlink: `clawcore unpair --config …` (stop ClawCore first). It logs the device out on WhatsApp's side and deletes the local session; if WhatsApp can't be reached, it deletes the local session and tells you to remove the device on the phone. `clawcore link-status` prints `{"linked": …, "account": …}`. `pair`, `unpair` and `link-status` refuse to run while ClawCore is running, because the session database has a single owner. If WhatsApp logs the session out, the logs show `whatsapp_logged_out` / `bridge_status: logged_out`; run `clawcore pair` again.

### Manual pairing test checklist (use a test account)

- [ ] `clawcore pair` shows a QR code; scanning it prints the linked chat ID.
- [ ] With that chat ID allowlisted, "hello" in "message yourself" gets a reply, and the reply does not trigger another reply (no echo loop).
- [ ] The phone shows "typing…" while a turn runs, and it stops after the reply.
- [ ] A message from a non-allowlisted contact gets no reply; the log shows `chat_rejected`.
- [ ] Restart `clawcore run` and send another message: no new QR code is needed (session reused).
- [ ] Send an image: the reply mentions an attachment, and `<data_dir>/media` is empty afterwards.
- [ ] `note: test` → approval prompt; plain "yes" (not a reply) does not run it; a WhatsApp *reply* to the prompt with "yes" runs it.
- [ ] Kill the bridge process (Task Manager / `kill`): the log shows a restart, and messages flow again.

## Status and diagnostics

`clawcore status --config …` shows:
- whether the gateway is running;
- each child's state (`Starting`/`Up`/`Backoff`/`Failed`/`Stopped`), restart count and PID;
- p50/p95 end-to-end latency per route;
- turn outcomes by status;
- approval outcomes by status: pending, approved, executed, denied, expired, superseded, cancelled, cancelled_restart, uncertain.

| symptom | log event | action |
|---|---|---|
| a child keeps restarting, then stops | `child_circuit_open` | read that child's stderr lines just above; fix; restart clawcore |
| worker exits at start | `worker_startup_failed` (with reason) | usually config or a missing `anthropic` extra |
| "credentials are not working" replies | `provider_auth_failed` | `ant auth login` or set `ANTHROPIC_API_KEY` |
| no replies on WhatsApp | `bridge_not_paired`, `bridge_status` | `clawcore pair`; check the phone is online |
| a chat gets nothing | `chat_rejected` (hashed chat id) | add the chat ID to `allowed_chats` |
| an approved action says "outcome unknown" | approval status `uncertain` | check the effect manually before retrying; nothing is retried automatically |

Logs never contain message text. A chat ID appears as an 8-hex pseudonym. To match a pseudonym to a chat ID, compute the first 4 bytes of `sha256(chat_id)` in hex.

## Data, retention, backup and restore

Data dir: `gateway.data_dir`, else `%LOCALAPPDATA%\ClawCore` (Windows) or `~/.local/share/ClawCore` (Linux) or `~/Library/Application Support/ClawCore` (macOS).

| file | owner | contents | retention |
|---|---|---|---|
| `gateway.db` | gateway | message-ID dedup, approvals, turn metrics | dedup: `dedup_retention_days` (7); metrics: 30 days; approvals: kept for audit (delete rows manually if needed) |
| `bridge/whatsmeow.db` | bridge | WhatsApp session keys (**sensitive**: equivalent to a logged-in device) | until unlinked |
| `worker/memory.db` | worker | message history, rolling summaries, notes | `memory_retention_days` (90), pruned at worker start |
| `media/` | bridge (writes), gateway (requests deletion) | downloaded attachments | deleted after each turn; swept after `media_retention_hours` (24) |
| `status.json`, `gateway.lock` | gateway | runtime status, single-instance lock | — |

Protect the data dir with OS permissions; it is not encrypted.

**Backup:**
- `clawcore backup <dest.db>` writes a consistent copy of `gateway.db` (`VACUUM INTO`); this is safe while running.
- For the worker and bridge DBs, stop clawcore and copy the files, including any `-wal`/`-shm` files.
- `whatsmeow.db` is optional to back up: re-pairing recreates it.

**Restore:** stop clawcore, replace the file (delete stale `-wal`/`-shm` next to it), start. If a DB fails its integrity check at startup, the process refuses to start and names the file. Restore that file from backup, or delete it to start empty. Deleting `gateway.db` loses dedup history and approvals (pending approvals are not executable after a restart anyway). Deleting `memory.db` loses notes and history.

**Migrations** run at startup inside a transaction per step. A failed step leaves the DB at the previous version and stops startup with the error. A DB newer than the binary is refused (`schema vN is newer`), so downgrades need a matching backup. Back up before upgrading.

## Upgrade

Stop, back up, pull, run `python scripts/dev.py build`, run `clawcore check-config`, start. whatsmeow tracks WhatsApp protocol changes. If the bridge starts failing after a WhatsApp update, rebuild with a newer `go.mau.fi/whatsmeow` (`cd bridge && go get go.mau.fi/whatsmeow@latest && go mod tidy`) and run the tests.

## Uninstall

Stop clawcore, unlink the device on the phone, and delete the data dir and the checkout. Nothing is installed system-wide: there is no service, registry entry or PATH change.
