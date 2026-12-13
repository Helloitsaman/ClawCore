"""Explicit, minimal provider check:
  python -m clawcore_worker.keycheck (--config PATH | --model ID [--model ID])

Reads a candidate key from stdin (first line; empty = use the stored key, the
environment, or an `ant auth login` profile). Looks up the configured fast and
heavy models with the free Models API, so it bills no tokens. Prints one JSON
line: {"ok": true, "source": ...} or {"ok": false, "error": "<plain language>"}.
Never prints, logs, or echoes the key.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config, secretstore


def check(key: str | None, models: list[str]) -> dict:
    try:
        import anthropic
    except ImportError:
        return {
            "ok": False,
            "error": "The Anthropic SDK is not installed. In worker/, run: uv sync --extra anthropic",
        }
    source = "entered"
    if not key:
        key, source = secretstore.anthropic_key()
    try:
        client = (
            anthropic.Anthropic(api_key=key, timeout=20, max_retries=0)
            if key
            else anthropic.Anthropic(timeout=20, max_retries=0)
        )
        for m in dict.fromkeys(models):
            client.models.retrieve(m)
    except anthropic.AuthenticationError:
        return {"ok": False, "error": "The key was rejected: it is wrong, revoked, or expired."}
    except anthropic.PermissionDeniedError:
        return {"ok": False, "error": "This key is not allowed to use the configured models."}
    except anthropic.NotFoundError:
        return {
            "ok": False,
            "error": f"A configured model was not found: {', '.join(models)}. Check the model IDs.",
        }
    except anthropic.RateLimitError:
        return {"ok": False, "error": "Rate limited by the provider. Wait a minute and try again."}
    except anthropic.APIConnectionError:
        return {"ok": False, "error": "Could not reach the Anthropic API. Check the internet connection."}
    except anthropic.APIStatusError as e:
        return {
            "ok": False,
            "error": f"The provider returned an error (HTTP {e.status_code}). Try again later.",
        }
    except (anthropic.AnthropicError, TypeError):
        # e.g. no credentials at all; the SDK's message names no secret
        return {"ok": False, "error": "No API key found. Save a key first, or sign in with `ant auth login`."}
    return {"ok": True, "source": source}


def main() -> int:
    ap = argparse.ArgumentParser(prog="clawcore_worker.keycheck")
    ap.add_argument("--config")
    ap.add_argument("--model", action="append", default=[])
    args = ap.parse_args()
    models = args.model
    if not models:
        try:
            cfg = config.load(Path(args.config or ""))
        except (ValueError, OSError) as e:
            print(json.dumps({"ok": False, "error": f"Config problem: {e}"}))
            return 1
        models = [cfg.fast_model, cfg.heavy_model]
    key = sys.stdin.readline().strip() or None
    result = check(key, models)
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
