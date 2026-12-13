# ClawCore UI — Claude Code Build Brief

## Goal

Build a simple, polished local user interface for configuring and operating the existing ClawCore project. The UI should make first-time setup, WhatsApp linking, API key configuration, starting/stopping the assistant, and viewing status easier for a non-developer.

Read the existing README, docs, configuration, command implementations, and tests before changing code. Reuse the current Rust gateway, Go bridge, Python worker, config schema, and safety rules. Do not replace working backend behavior or invent a second configuration source.

## Product principles

- Make the first run a guided setup wizard with plain language, progress, and actionable errors.
- Prefer safe defaults and explain what each setting does in brief, understandable language.
- Keep the current terminal simulator available as a no-account, no-key way to try ClawCore.
- Make live WhatsApp pairing and external model calls explicit actions. Never start them silently.
- Do not expose an unauthenticated network listener. The current project uses local child processes and stdio IPC; preserve that model. Inspect the existing architecture and choose a local UI-to-daemon bridge that works on Windows and can be secured, such as a dedicated child-process control protocol or a permission-restricted local named pipe. Do not add localhost HTTP unless the architecture is deliberately reviewed and the interface is authenticated and bound to loopback.
- Keep the UI usable at a small desktop window size and accessible by keyboard, with clear focus states, labels, and readable contrast.

## Visual reference: uieg

Use the reference image the user is saving in the project root under the name uieg (look for a file or folder beginning with that name, including an image extension). Inspect it before building the visual design when it is available. If it is not present yet, use the visual description below and continue.

The image shows a retro pixel-art victory scene: deep midnight/navy sky, layered blue-cyan clouds and distant city skyline, small neon stars/glitches, chunky pixel lettering in warm yellow with hot-pink/orange shadows, and a glowing trophy centered near the bottom. Use this as the visual language for ClawCore: playful, confident, memorable, and distinctly pixel-art inspired.

Adapt the mood to a useful desktop control panel rather than copying the image literally:

- Use a dark navy background with layered midnight-blue surfaces. Use cyan/blue for active and connected states, warm yellow for primary actions or highlights, and pink/coral sparingly for alerts and secondary emphasis.
- Give the Home screen a compact pixel-art skyline or starfield accent and a trophy/checkpoint-inspired “All systems ready” hero when setup succeeds. Treat setup completion as a small celebratory win; do not make every screen a game screen.
- Use pixel-style headings, icon accents, and borders in moderation. Use a clean, highly legible UI font for paragraphs, forms, logs, and settings; prioritize scanning and accessibility over decorative effects.
- Use restrained pixel-art motion for pairing progress, startup, and success. Respect reduced-motion settings and never make animation the only indication of state.
- Keep setup steps, API-key entry, QR pairing, chat allowlisting, process status, and error recovery visually calm and obvious. The user should always know what to do next.
- Draw original CSS/SVG/canvas pixel-art accents or create original assets. Treat the reference only as inspiration: do not embed or reproduce the watermarked Adobe Stock image, its watermark, or its exact composition.
- Maintain strong text contrast, visible keyboard focus, accessible labels, and useful layouts at narrow window sizes. Avoid tiny pixel fonts for body copy.
## Provider and model discovery

Support Anthropic and OpenAI-compatible API services, with selectable presets for OpenAI, OpenRouter, Gemini, Groq, and DeepSeek, plus a custom base URL. An API key by itself does not reveal its provider, endpoint, or protocol. Ask the user to select a preset or provide the API base URL; after that, fetch the models available to that key and let the user choose quick and complex routes.

Store keys separately per provider in the OS secret store. Never infer a provider only from a key prefix, persist keys in TOML, or send them in command-line arguments. OpenAI-compatible services must expose /models and /chat/completions; explain that proprietary APIs that lack this compatibility need a dedicated adapter and cannot be auto-detected from a key.

## Setup wizard

Build a first-run wizard with these steps:

1. **Welcome and prerequisites** — explain what runs locally and what requires internet access. Detect Rust, Go, Python, and uv; show installed/missing status and exact remediation. Do not install software or alter PATH without the user initiating that action.
2. **Choose a mode** — Simulator (fake provider, no WhatsApp account or API key) or WhatsApp + AI provider.
3. **Provider and API key** — allow the user to choose a supported provider. For Anthropic, accept the key in a masked field, validate it with a minimal provider check only after explicit consent, and store it using Windows Credential Manager / OS keychain or another appropriate secret store. Never write keys to TOML, logs, crash reports, telemetry, or command-line arguments. Offer clear replace/remove controls. If secure storage is unavailable, explain the limitation and offer an environment-variable setup path without printing the secret.
4. **WhatsApp linking** — explain Linked Devices, then run the existing pair flow and display the QR code safely in the UI if supported. Show pairing progress and the linked chat ID. Pairing must be an explicit user action. Explain that whatsmeow is an unofficial client and may be restricted by WhatsApp.
5. **Allowed chats** — let the user select/add the intended chat IDs to the allowlist. Default to the user's own chat only if pairing explicitly reports it and the user confirms. All other chats remain denied. Do not collect or upload contacts.
6. **Review and finish** — show a readable summary, let the user go back and edit, write only non-secret settings to the project config, validate the config using the existing command, then offer to start ClawCore.

The wizard must be resumable after closing the UI. Never mark setup complete if validation or pairing failed.

## Main application screens

### Home / status

Show whether the gateway, bridge, and worker are running, their health/readiness, restart counts, selected provider/model route, and last error in plain language. Provide Start, Stop, Restart, and Open Logs actions. Confirm before stopping an active turn or restarting a paired bridge.

### WhatsApp

Show pairing state, linked chat identity, allowlisted chats, and last connection status. Provide Link/Re-link and Unlink actions with confirmation. Do not display session database contents or secrets.

### Provider and models

Show provider, configured fast/heavy models, and whether credentials are available without revealing them. Include a masked credential replacement flow using the OS secret store. Validate model settings before saving and explain provider errors without exposing request headers or key values.

### Tools and approvals

List registered tools, whether each is READ or WRITE, and whether it is enabled. Keep the backend default-deny policy authoritative. The UI must not enable an unregistered tool or bypass Rust approval checks. Any UI-based approval feature requires a separately designed, authenticated local approval path bound to the exact proposal, chat, payload digest, and expiry; otherwise approvals remain in WhatsApp.

### Activity and diagnostics

Show recent operational events, health failures, latency summaries, and setup/test results. Respect the existing log policy: do not show message bodies, API keys, WhatsApp session data, or sensitive tool payloads. Allow exporting a redacted diagnostic bundle only after preview and user confirmation.

### Configuration / advanced

Provide beginner-friendly controls for allowlisted chats, debounce, timeouts, retention, and enabled tools. Put raw configuration behind an advanced view. Validate edits before saving, preserve unknown supported config where possible, and offer a backup before migrations or risky edits.

## Implementation approach

1. Audit the codebase and identify existing commands/APIs that can support UI operations. Document the selected UI framework and local control channel before implementation.
2. Build a clickable UI shell and simulator mode first. Use fake process state and fake events only in development; label them clearly.
3. Implement setup detection and config validation using existing project code. Avoid duplicating config parsing rules in the frontend.
4. Add secure provider-secret storage and an explicit provider validation flow.
5. Add WhatsApp pairing and allowlist management through the existing bridge/gateway path.
6. Add daemon lifecycle, status, and redacted diagnostics.
7. Add packaging only after the UI works from a development checkout. Keep the simulator path easy to run.

Keep UI-specific code isolated from core daemon logic. Do not make the backend depend on a browser session or GUI being open. Preserve CLI commands for automation and troubleshooting.

## Acceptance criteria

- A new user can launch the UI, discover missing prerequisites, and run the simulator without WhatsApp or an API key.
- The user can configure an Anthropic API key through a masked input, save it to OS-backed secure storage, verify availability without revealing it, replace it, and remove it.
- No secret is written to config files, logs, process arguments, or diagnostic exports.
- The user can pair WhatsApp by scanning a QR code, see the resulting chat ID, explicitly allowlist it, and start the daemon.
- A non-allowlisted chat remains rejected; the UI cannot override tool approval policy.
- Start/stop/restart and health status reflect actual process state and report failures in actionable language.
- The simulator and existing CLI workflows continue to work.
- UI tests cover setup navigation, validation errors, secret masking, allowlist behavior, and daemon lifecycle using fakes; integration tests use the simulator and require no live account or API key.
- Document how to run the UI in development and how it communicates securely with the local daemon.

## Claude Code instructions

Implement this in small buildable milestones. Start by reporting the repository findings and proposed UI architecture, then continue implementation without waiting for approval unless an unresolved choice would expose secrets, weaken access control, or require a live external action. Follow the repository's AGENTS.md instructions. Run relevant formatters, checks, and tests after each milestone; report exact commands and results. Update the README with UI launch instructions only when the UI actually runs.

