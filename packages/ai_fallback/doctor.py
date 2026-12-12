"""Explicit smoke probes; no secrets or provider error bodies printed."""
import argparse
import json
import os
from pathlib import Path
import tempfile
from contextlib import closing

import runtime
import sys
sys.path.insert(0, str(runtime.ROOT.parent))
from ai_fallback import extras

parser = argparse.ArgumentParser()
actions = parser.add_mutually_exclusive_group(required=True)
actions.add_argument("--probe", choices=("anthropic", "codex", "api", "gemini", "groq"))
actions.add_argument("--status", action="store_true")
args = parser.parse_args()
if args.status:
    with closing(runtime._db()) as con:
        status = runtime.token_status(con)
        status["routes"] = list(runtime.routes())
        status["anthropic"] = runtime.anthropic_status(con)
        status["additional_providers"] = {name: {
            "enabled": item["enabled"], "model": item["model"],
            "key_configured": bool(os.environ.get(name.upper() + "_API_KEY") or
                                   (item["key_file"] and Path(item["key_file"]).is_file())),
            "local_daily_tokens": item["daily_tokens"],
            "local_daily_requests": item["daily_requests"]
        } for name, item in extras.config().items()}
        print(json.dumps(status, indent=2))
    raise SystemExit(0)
os.environ["AI_FALLBACK_MAX_OUTPUT_TOKENS"] = "1024"
with tempfile.TemporaryDirectory(prefix="ai-fallback-probe-") as folder:
    try:
        if args.probe == "anthropic":
            with closing(runtime._db()) as con:
                result = runtime._anthropic("Reply with exactly OK.", "Reply with exactly OK.", "haiku", (), 120, con)
        elif args.probe == "codex":
            result = runtime._codex("Reply with exactly OK.", "gpt-5.6-luna", "low", (), Path(folder), 120)
        elif args.probe == "api":
            with closing(runtime._db()) as con:
                result = runtime._api("Reply with exactly OK.", "gpt-5.6-luna", "low", (), 120, con)
        else:
            with closing(runtime._db()) as con:
                result = extras.call(args.probe, "Reply with exactly OK.", "gpt-5.6-luna", (), 120, con)
        print(args.probe + ": " + ("PASS" if result.strip() == "OK" else "UNEXPECTED_OUTPUT"))
    except Exception as exc:
        print(args.probe + ": FAILED (" + type(exc).__name__ + ")")
        raise SystemExit(1)
