"""Stand-in for `clawcore pair --json` in UI tests."""

import json
import sys

mode = sys.argv[1]


def emit(kind, payload):
    print(json.dumps({"version": 1, "type": kind, "payload": payload}), flush=True)


rows = ["1111111" + "0" * 14] * 21
emit("pair.qr", {"rows": rows, "timeout_secs": 20})
if mode == "ok":
    emit("pair.syncing", {})
    emit("pair.linked", {"account": "wa:15551234567@s.whatsapp.net"})
    sys.exit(0)
emit("pair.failed", {"reason": "pairing ended: timeout"})
print("clawcore: pair failed (exit code: 1)", file=sys.stderr)
sys.exit(1)
