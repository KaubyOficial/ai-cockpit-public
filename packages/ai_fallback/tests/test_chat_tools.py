"""chat_route(..., tools=...) (Story 9.6): additive. Without `tools` the wire bytes, the return value
and the ledger/event rows are byte-for-byte those of the code before the parameter existed
(golden file captured from the pre-change code); with `tools` each provider format is exercised
with fake HTTP only (shapes copied from the measured spike docs/spikes/09-ferramentas.md)."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))
from ai_fallback import chat, runtime
from ai_fallback.runtime import Unavailable
from ai_fallback.tests.test_chat import (HISTORY, anthropic_body, compat_body, events, fake,  # noqa: F401
                                         isolated, rows)

GOLDEN = Path(__file__).with_name("golden_chat_no_tools.json")

TOOLS = [{"name": "ler_arquivo", "description": "Lê um arquivo.",
          "parameters": {"type": "object", "properties": {"caminho": {"type": "string"}},
                         "required": ["caminho"]}}]


def capture(monkeypatch, tools_kw):
    """Run the three provider paths with fixed fakes; return everything observable."""
    out = {}
    wire = []

    def responses(req):
        data = json.loads(req.data)
        wire.append([req.full_url, req.data.decode(), sorted(req.headers.items())])
        if req.full_url.endswith("/responses/input_tokens"):
            return {"input_tokens": 40}
        return {"status": "completed", "model": "gpt-5.6-luna",
                "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50},
                "output": [{"type": "reasoning"}, {"type": "message", "content": [
                    {"type": "output_text", "text": "quatro"}]}]}

    def anthropic(req):
        wire.append([req.full_url, req.data.decode(), sorted(req.headers.items())])
        return anthropic_body()

    def compat(req):
        wire.append([req.full_url, req.data.decode(), sorted(req.headers.items())])
        return compat_body()

    fake(monkeypatch, anthropic)
    out["anthropic"] = chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", system="SYS",
                                       key="sk-ant-x", **tools_kw)
    fake(monkeypatch, responses)
    out["api"] = chat.chat_route("api", HISTORY, model="gpt-5.6-luna", system="SYS", key="sk-test", **tools_kw)
    fake(monkeypatch, compat)
    out["gemini"] = chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", system="SYS", key="k",
                                    daily_requests=5, **tools_kw)
    out["wire"] = wire
    out["ledger"] = [list(r) for r in rows("SELECT token_group, model, reserved, actual, input_tokens, output_tokens FROM token_ledger")]
    out["events"] = [list(r) for r in events()]
    return json.loads(json.dumps(out))


def test_without_tools_everything_is_identical_to_the_pre_change_golden(monkeypatch):
    got = capture(monkeypatch, {})
    assert got == json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_tools_none_is_the_same_as_not_passing_it(monkeypatch):
    got = capture(monkeypatch, {"tools": None})
    assert got == json.loads(GOLDEN.read_text(encoding="utf-8"))
