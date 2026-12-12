"""Claude API route: first in the chain (Claude API → Claude CLI → Codex → …), every project."""
import importlib.util
import io
import json
from pathlib import Path
import urllib.error

import pytest

spec = importlib.util.spec_from_file_location("runtime_anthropic", Path(__file__).parents[1] / "runtime.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
_real_anthropic = r._anthropic


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    for name in ("AI_FALLBACK_ENABLED", "AI_FALLBACK_FREE_ONLY", "AI_FALLBACK_ANTHROPIC",
                 "ANTHROPIC_FALLBACK_MODEL", "AI_FALLBACK_ANTHROPIC_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(r, "_codex", lambda *a: pytest.fail("Unexpected real Codex call"))
    monkeypatch.setattr(r, "_api", lambda *a: pytest.fail("Unexpected real OpenAI call"))
    monkeypatch.setattr(r.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected network"))


def quota():
    raise r.Unavailable("quota")


class Response:
    def __init__(self, body):
        self.body = json.dumps(body).encode()
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self): return self.body


def key(tmp_path, monkeypatch):
    path = tmp_path / "anthropic.key"
    path.write_text("sk-ant-test_secret")
    monkeypatch.setenv("ANTHROPIC_FALLBACK_KEY_FILE", str(path))


def ok_body(text="ok", stop="end_turn"):
    return {"model": "claude-sonnet-5-5", "stop_reason": stop,
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "output_tokens": 30}}


def test_chain_order_is_claude_api_then_cli_then_codex(tmp_path, monkeypatch):
    calls = []
    def anthropic(*a):
        calls.append("anthropic")
        raise r.Unavailable("anthropic_http_529")
    def codex(*a):
        calls.append("codex")
        return "from codex"
    monkeypatch.setattr(r, "_anthropic", anthropic)
    monkeypatch.setattr(r, "_codex", codex)
    assert r.routes()[:4] == ("anthropic", "claude", "codex", "api")
    assert r.complete("input", cwd=tmp_path, primary=quota) == "from codex"
    assert calls == ["anthropic", "codex"]


def test_claude_api_answers_before_codex(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "_anthropic", lambda *a: "from claude api")
    assert r.complete("input", cwd=tmp_path, primary=quota) == "from claude api"


def test_free_only_and_switch_off(monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_FREE_ONLY", "1")
    assert r.routes() == ("claude", "codex")
    monkeypatch.delenv("AI_FALLBACK_FREE_ONLY")
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "0")
    assert "anthropic" not in r.routes() and r.routes()[:3] == ("claude", "codex", "api")


def test_agent_goes_to_system_and_tier_picks_current_model(tmp_path, monkeypatch):
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "translate.md").write_text("---\nmodel: opus\n---\nKeep IDs and colours.")
    seen = {}
    def anthropic(system, prompt, family, images, timeout, con):
        seen.update(system=system, prompt=prompt, family=family, images=images)
        return "done"
    monkeypatch.setattr(r, "_anthropic", anthropic)
    assert r.complete("original", cwd=tmp_path, agent="translate", images=("f.png",), primary=quota) == "done"
    assert "Keep IDs and colours." in seen["system"] and "não publique" in seen["system"]
    assert seen["prompt"] == "original" and seen["family"] == "opus" and seen["images"] == ("f.png",)


def test_payload_headers_usage_and_no_secret_in_body(tmp_path, monkeypatch):
    key(tmp_path, monkeypatch)
    img = tmp_path / "frame.png"
    img.write_bytes(b"image-data")
    def urlopen(req, **kw):
        data = json.loads(req.data)
        assert req.full_url == r.ANTHROPIC_URL
        assert req.headers["X-api-key"] == "sk-ant-test_secret"
        assert b"sk-ant-test_secret" not in req.data
        assert req.headers["Anthropic-beta"] == "server-side-fallback-2026-07-01"
        assert data["model"] == "claude-sonnet-5-5" and data["fallbacks"] == "default"
        assert data["output_config"] == {"effort": "high"} and data["system"] == "SYS"
        assert data["messages"][0]["content"][0]["source"]["media_type"] == "image/png"
        assert data["messages"][0]["content"][1] == {"type": "text", "text": "hello"}
        return Response(ok_body())
    monkeypatch.setattr(r.urllib.request, "urlopen", urlopen)
    with r._db() as con:
        assert _real_anthropic("SYS", "hello", "sonnet", (img,), 30, con) == "ok"
        status = r.anthropic_status(con)
    assert status["used"] == 150 and status["calls"] == 1 and status["limit"] is None


def test_haiku_has_no_refusal_fallback_and_override_keeps_defaults(tmp_path, monkeypatch):
    key(tmp_path, monkeypatch)
    sent = []
    def urlopen(req, **kw):
        sent.append((json.loads(req.data), dict(req.headers)))
        return Response(ok_body())
    monkeypatch.setattr(r.urllib.request, "urlopen", urlopen)
    with r._db() as con:
        _real_anthropic("S", "p", "haiku", (), 30, con)
        monkeypatch.setenv("ANTHROPIC_FALLBACK_MODEL", "claude-sonnet-4-6")
        _real_anthropic("S", "p", "opus", (), 30, con)
    (haiku, h1), (override, h2) = sent
    assert haiku["model"] == "claude-haiku-5-5" and "fallbacks" not in haiku and "Anthropic-beta" not in h1
    assert override["model"] == "claude-sonnet-4-6" and "output_config" not in override and "fallbacks" not in override


@pytest.mark.parametrize("code,body,reason", [
    (529, {}, "anthropic_http_529"), (429, {}, "anthropic_http_429"), (402, {}, "anthropic_http_402"),
    (400, {"error": {"message": "Your credit balance is too low to access the Anthropic API."}}, "anthropic_credit")])
def test_availability_failures_advance(tmp_path, monkeypatch, code, body, reason):
    key(tmp_path, monkeypatch)
    def urlopen(req, **kw):
        raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(json.dumps(body).encode()))
    monkeypatch.setattr(r.urllib.request, "urlopen", urlopen)
    with r._db() as con, pytest.raises(r.Unavailable, match=reason):
        _real_anthropic("S", "p", "sonnet", (), 30, con)


def test_unknown_400_is_loud_not_silent(tmp_path, monkeypatch):
    key(tmp_path, monkeypatch)
    def urlopen(req, **kw):
        raise urllib.error.HTTPError(req.full_url, 400, "x", {}, io.BytesIO(b'{"error":{"message":"bad field"}}'))
    monkeypatch.setattr(r.urllib.request, "urlopen", urlopen)
    with r._db() as con, pytest.raises(RuntimeError, match="verificar"):
        _real_anthropic("S", "p", "sonnet", (), 30, con)


def test_missing_key_never_calls_network(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_FALLBACK_KEY_FILE", str(tmp_path / "missing.key"))
    with r._db() as con, pytest.raises(r.Unavailable, match="key_unavailable"):
        _real_anthropic("S", "p", "sonnet", (), 30, con)


def test_refusal_and_cutoff_advance_without_pausing_the_route(tmp_path, monkeypatch):
    key(tmp_path, monkeypatch)
    bodies = [ok_body(stop="refusal"), ok_body(stop="max_tokens"), ok_body("third")]
    monkeypatch.setattr(r.urllib.request, "urlopen", lambda req, **kw: Response(bodies.pop(0)))
    monkeypatch.setattr(r, "_codex", lambda *a: "codex")
    assert r.complete("a", cwd=tmp_path, primary=quota) == "codex"
    assert r.complete("b", cwd=tmp_path, primary=quota) == "codex"
    # The route was not put on cooldown: the third request still reaches the Claude API.
    with r._db() as con:
        con.execute("DELETE FROM cooldown WHERE provider='claude'")
        con.commit()
    assert r.complete("c", cwd=tmp_path, primary=quota) == "third"


def test_outage_pauses_the_claude_api_route(tmp_path, monkeypatch):
    calls = []
    def anthropic(*a):
        calls.append(1)
        raise r.Unavailable("anthropic_http_529")
    monkeypatch.setattr(r, "_anthropic", anthropic)
    monkeypatch.setattr(r, "_codex", lambda *a: "codex")
    r.complete("a", cwd=tmp_path, primary=quota)
    r.complete("b", cwd=tmp_path, primary=quota)
    assert len(calls) == 1


def test_weekly_limit_exit_is_availability_and_content_is_not(tmp_path, monkeypatch):
    assert r.availability_error("Claude AI weekly usage limit reached · resets Mon 9am")
    assert r.availability_error("You've used 100% of your weekly limit")
    assert r._CLI_LIMIT_REPLY.match("You've hit your weekly limit · resets 5pm")
    assert r._CLI_LIMIT_REPLY.match("5-hour limit reached ∙ resets 3pm")
    # A real answer about weekly limits is not a quota notice.
    assert not r._CLI_LIMIT_REPLY.match("Germany's new weekly cash limit explained")
    # A API do Claude é a rota principal; esta asserção exercita especificamente a
    # interpretação da resposta do CLI, por isso desliga a rota anterior.
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "0")
    monkeypatch.setattr(r, "_anthropic", lambda *a: pytest.fail("valid answer must not fall back"))
    assert r.complete("t", cwd=tmp_path, primary=lambda: "Weekly withdrawal limit: 500 €") == "Weekly withdrawal limit: 500 €"
