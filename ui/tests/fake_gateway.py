"""Stand-in for `clawcore run --control` in UI tests (no real processes)."""

import json
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
if mode == "locked":
    print("clawcore: another clawcore is already running with data dir X (stop it first)", file=sys.stderr)
    sys.exit(1)


def emit(kind, payload):
    print(json.dumps({"version": 1, "type": kind, "timestamp": 0, "payload": payload}), flush=True)


up = {"state": "Up", "restarts": 0, "pid": 1}
emit(
    "status", {"children": {"bridge": up, "worker": up}, "active_turns": 0, "chats": 0, "link": {"state": "simulator"}}
)
print(
    json.dumps({"level": "info", "event": "gateway_start", "note": "key sk-ant-api03-SHOULDNOTAPPEAR"}), file=sys.stderr
)
for line in sys.stdin:
    msg = json.loads(line)
    if msg["type"] == "shutdown":
        break
    if msg["type"] == "console":
        emit("sim.outbound", {"chat_id": "sim:me", "text": "Echo: " + msg["line"]})
print(json.dumps({"level": "info", "event": "gateway_shutdown"}), file=sys.stderr, flush=True)
time.sleep(0.05)
