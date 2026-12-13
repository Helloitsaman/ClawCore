# Architecture decision log

Short records; newest last. Each entry is "decision — why — consequence".

**D1. Three processes, stdio NDJSON, no listeners.** Rust gateway supervises the Go bridge and the Python worker over piped stdio. Stdio works the same on Windows and Unix, needs no ports or auth, and gives free orphan protection (children exit on stdin EOF). Consequence: one gateway per data dir (enforced with an OS file lock); UDS can be added later behind the same envelope.

**D2. Exclusive database ownership.** `gateway.db` (Rust: dedup, approvals, metrics), `bridge/whatsmeow.db` (Go: WhatsApp session), `worker/memory.db` (Python: turns, summaries, notes). All use SQLite WAL with `PRAGMA user_version` migrations applied in transactions and an integrity check at open; a failed check refuses to start with a restore hint. `clawcore status`/`backup` open `gateway.db` read-only. WAL is neither encryption nor a backup.

**D3. Pure-Go SQLite (`modernc.org/sqlite`) for whatsmeow.** There is no C toolchain for cgo on the dev machine, and a pure-Go build avoids one per platform. whatsmeow's `sqlstore.NewWithDB(db, "sqlite3")` works with it. Rust uses `rusqlite` with bundled SQLite (MSVC/cc builds it).

**D4. Python worker is stdlib-only; Anthropic SDK is an optional extra.** The simulator, tests and CI need no third-party Python packages. `provider = "anthropic"` needs `uv sync --extra anthropic`, and the worker command must point at that venv (`anthropic` 2.20.x is pinned in `worker/uv.lock`).

**D5. Default models: `claude-opus-5-5` on both routes; the routes differ by effort.** Fast route uses `effort = "low"`, heavy uses `"medium"`. Model choice is a deployment decision, so every model and effort is config. Server-side refusal fallback (`fallbacks: "default"`) is on by default and switchable for models that lack it. Credentials come only from the environment or `ant auth login`.

**D6. Deterministic routing first.** Regex rules pick route and candidate tools (`worker/clawcore_worker/router.py`) behind a `route(text, has_media)` interface. The versioned eval set (`worker/eval/router_v1.jsonl`) gives the measured baseline. ONNX is deferred until a learned model beats this on that set (see CHECKLIST, Phase 7). The router can only select tools; it can never authorize a write.

**D7. Approval binding.** A WRITE tool call inside a turn becomes a proposal and is never executed there. The gateway recomputes the payload digest, stores a one-time pending row (proposal ID, chat, tool, args, digest, code, TTL) and asks the user. Only two inputs approve:
- a one-word yes/no sent as a *reply to the approval prompt* (bound to its provider message ID);
- `approve CODE` / `deny CODE` with the proposal's 6-character code, in the same chat.

The `pending→approved` transition is an atomic compare-and-set that checks chat and expiry. Then `tool.execute` carries the gateway's stored payload. The worker re-checks proposal ID, chat, tool, args and digest against its own one-time, in-memory proposal book. A new proposal supersedes the old one. Any other "yes", a wrong code, a wrong chat or a duplicate is refused.

**D8. Fail closed on restart.** On gateway start, `pending` approvals become `cancelled_restart`, and `approved` ones with no result become `uncertain` (never re-run). The worker's proposal book is memory-only, so a worker restart invalidates every earlier proposal. A worker crash during execution marks the action `uncertain` and tells the user.

**D9. Chat actor model.** One Tokio task per chat owns its debounce buffer, active turn, FIFO queue and executing action. The rules:
- **Debounce:** `debounce_ms` from the latest message, capped at `debounce_max_ms` from the first; typing extends it but never past the cap.
- **During a turn:** new messages queue, and when the turn ends they start a fresh debounce window, so nothing is silently discarded.
- **Cancel:** `/cancel` (or `cancel`/`stop`) cancels the active turn and drops the queue. Otherwise it clears the buffer or cancels a pending approval.
- **Every terminal state** (ok, error, cancelled, timeout, worker_down) goes through one `finish` path: presence paused, media cleanup, metrics, queue release.
- MERGE triage is deferred.

**D10. Media.** The bridge downloads media only for allowlisted chats, size-capped, as random `0600` files. The gateway validates paths (canonical, inside the media dir, regular file); the worker re-validates. Files are deleted after the turn and swept after `media_retention_hours` regardless. Attachments are described to the model, not processed; vision and transcription are later milestones.

**D11. Logging.** All three processes log JSON to stderr. Message text, tool arguments and credentials are never logged; chat IDs are logged as an 8-hex SHA-256 pseudonym. Provider errors log class/status only.

**D12. Go 1.26+, Rust 1.89+, Python 3.11+.** These are the minimums set by dependencies: whatsmeow and modernc need Go 1.26; `File::try_lock` and the dependencies' `rust-version` need Rust 1.89; `tomllib` and `datetime.UTC` need Python 3.11.

**D13. WhatsApp via whatsmeow is unofficial.** It is a reverse-engineered multi-device client, not the WhatsApp Business Platform. It can break when WhatsApp changes its protocol, and Meta may restrict accounts that use it. Pairing is an explicit operator step (`clawcore pair`); the default and test path is the simulator. Use a test account first.

**D14. Desktop UI: Tkinter, standard library only.** It ships with Python on Windows, has no build step, and adds no dependency or web runtime. It can draw the pixel-art accents on a canvas. Tauri or egui would add a Node/WebView or Rust GUI toolchain for little gain. Accessibility trade-off: keyboard use and focus are good, but screen-reader support in Tk is weak.

**D15. UI ↔ daemon over the gateway's own stdio (`run --control`).** It needs no socket, named pipe, port or auth tokens, because only the parent process holds the pipe handles. This matches the existing child-process NDJSON model, and the daemon does not depend on the UI. Trade-off: the UI only controls a gateway it started itself. A gateway started from a terminal is detected through the data-dir lock and reported, not controlled. A persistent background service with a UI attaching to it would need an authenticated, ACL-restricted named pipe; that is deferred with packaging.

**D16. API key in Windows Credential Manager.** It is a generic credential for the current user, read by the worker at startup (environment variable first, `ant auth login` profile last). It is written via `advapi32` with no extra dependency. Keys never go into TOML, logs, diagnostics or argv; the key check gets the key over stdin. Other OS stores are not done yet; those platforms use the environment variable or `ant auth login`.

**D17. One owner for the WhatsApp session, also while pairing.** `pair`, `unpair` and `link-status` take the same data-dir lock as `run`. To show the linked account while running, the bridge reports it in `bridge.status connected` instead of a second process opening the session DB. Pairing before any chat is allowed uses a throwaway config with a placeholder allowlist entry that can never match a real chat (the gateway rejects an empty allowlist); the config is deleted afterwards.

**D18. `check-config` validates the worker section too.** The gateway runs the worker with `--check-config`, so models, efforts and tool names are checked by the code that uses them, not duplicated in the UI.

## Threat assumptions

- **In scope:**
  - messages from non-allowlisted chats: dropped before any processing;
  - prompt injection that tries to run a write: it can only produce a proposal, which needs a bound human approval;
  - accidental approval: an unrelated "yes" is never accepted;
  - malformed or oversized IPC;
  - path traversal and symlink escape in media handling;
  - leaking content or secrets to logs.
- **Out of scope:** a compromised worker or any local process running as the same OS user. Such a process can read the worker's credentials and databases directly; the gateway's gate prevents *accidental* execution, not a malicious local process. Keep write credentials narrow. For stronger isolation, put real write operations behind a separately restricted broker or OS account (future work).
- The desktop UI is a local, same-user process. It can start and stop the daemon and edit the config file, which the same user could do anyway. It cannot approve actions, enable unregistered tools or bypass the allowlist: those decisions stay in the gateway and worker.
- No shell tool exists. Any future file tool must be rooted at configured directories with canonicalization (the media helpers already follow this pattern).
