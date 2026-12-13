"""Evaluate routers on the versioned labeled set (router_v1.jsonl).

  python eval/eval_router.py          (from worker/)

Reports route accuracy, tool-set exact match, per-tool precision/recall and the
false tool-need rate (tools selected when none were needed). Compares the
deterministic router with a trivial baseline (no tools, always fast). Any learned
classifier (e.g. ONNX) must beat the deterministic router here before adoption.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clawcore_worker.router import DeterministicRouter, Route  # noqa: E402

DATA = Path(__file__).with_name("router_v1.jsonl")


class Baseline:
    def route(self, text: str, has_media: bool = False) -> Route:
        return Route("fast", [])


def evaluate(router, rows) -> dict:
    route_ok = exact = no_need = false_need = 0
    tp: dict[str, int] = {}
    fp: dict[str, int] = {}
    fn: dict[str, int] = {}
    t0 = time.perf_counter()
    for r in rows:
        got = router.route(r["text"], r.get("media", False))
        want, have = set(r["tools"]), set(got.tools)
        route_ok += got.name == r["route"]
        exact += want == have
        if not want:
            no_need += 1
            false_need += bool(have)
        for t in have & want:
            tp[t] = tp.get(t, 0) + 1
        for t in have - want:
            fp[t] = fp.get(t, 0) + 1
        for t in want - have:
            fn[t] = fn.get(t, 0) + 1
    us = (time.perf_counter() - t0) / len(rows) * 1e6
    tools = sorted(set(tp) | set(fp) | set(fn))
    per_tool = {
        t: (
            tp.get(t, 0) / max(1, tp.get(t, 0) + fp.get(t, 0)),
            tp.get(t, 0) / max(1, tp.get(t, 0) + fn.get(t, 0)),
        )
        for t in tools
    }
    return {
        "route_acc": route_ok / len(rows),
        "tools_exact": exact / len(rows),
        "false_tool_need": false_need / max(1, no_need),
        "per_tool": per_tool,
        "us_per_msg": us,
    }


def main() -> None:
    rows = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]
    print(f"dataset {DATA.name}: {len(rows)} examples")
    for name, router in [("baseline(no tools, fast)", Baseline()), ("deterministic", DeterministicRouter())]:
        m = evaluate(router, rows)
        print(
            f"  {name:<26} route_acc={m['route_acc']:.2f} tools_exact={m['tools_exact']:.2f} "
            f"false_tool_need={m['false_tool_need']:.2f} latency={m['us_per_msg']:.1f}us/msg"
        )
        for t, (p, r) in m["per_tool"].items():
            print(f"      {t:<14} precision={p:.2f} recall={r:.2f}")


if __name__ == "__main__":
    main()
