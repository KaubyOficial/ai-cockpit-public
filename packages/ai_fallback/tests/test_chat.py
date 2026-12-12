"""AI Cockpit chat layer (chat.py): one provider, many messages, fake HTTP only."""
import io
import json
from pathlib import Path
import sys
import time
import urllib.error

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))
from ai_fallback import chat, extras, runtime

SECRET = "sk-ant-SECRET_chat_key"
HISTORY = [{"role": "user", "content": "Oi"}, {"role": "assistant", "content": "Olá!"},
           {"role": "user", "content": "Quanto é 2+2?"}]


class Response:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self): return self.body


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    for name in ("AI_FALLBACK_ENABLED", "AI_FALLBACK_FREE_ONLY", "AI_FALLBACK_ANTHROPIC", "OPENAI_API_KEY",
                 "ANTHROPIC_FALLBACK_MODEL", "AI_FALLBACK_ANTHROPIC_MAX_TOKENS", "AI_FALLBACK_MAX_OUTPUT_TOKENS",
                 "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AI_FALLBACK_KEY_FILE", str(tmp_path / "no-openai.key"))
    cfg = extras.config()
    for entry in cfg.values():
        entry["key_file"] = ""  # never read a real key from ~/.secrets in tests
    monkeypatch.setattr(extras, "config", lambda: cfg)
    monkeypatch.setattr(runtime, "_codex", lambda *a: pytest.fail("Unexpected real Codex call"))
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Unexpected network"))
    return cfg


def fake(monkeypatch, handler):
    """Replace urlopen with handler(req) -> body dict; records every request."""
    seen = []

    def urlopen(req, timeout=None):
        seen.append(req)
        result = handler(req)
        if isinstance(result, Exception):
            raise result
        return Response(result)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", urlopen)
    return seen


def http_error(req, code, body=b"{}"):
    return urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(body))


def rows(sql="SELECT * FROM token_ledger"):
    with runtime._db() as con:
        return con.execute(sql).fetchall()


def events():
    return rows("SELECT provider, model, status, request FROM events")


def anthropic_body(text="quatro", stop="end_turn", model="claude-sonnet-5-5"):
    return {"model": model, "stop_reason": stop,
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 20, "output_tokens": 30}}


# ------------------------------------------------------------------ Anthropic

def test_anthropic_payload_history_system_ledger_and_event(monkeypatch):
    def handler(req):
        data = json.loads(req.data)
        assert req.full_url == runtime.ANTHROPIC_URL
        assert req.headers["X-api-key"] == SECRET and req.headers["Anthropic-version"] == "2023-06-01"
        assert req.headers["Anthropic-beta"] == "server-side-fallback-2026-07-01"
        assert data["model"] == "claude-sonnet-5-5" and data["fallbacks"] == "default"
        assert data["system"] == "SYS" and data["max_tokens"] == 32000
        assert data["messages"] == HISTORY
        assert SECRET.encode() not in req.data
        return anthropic_body()
    seen = fake(monkeypatch, handler)
    result = chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", system="SYS", key=SECRET)
    assert len(seen) == 1
    assert result == {"text": "quatro", "model": "claude-sonnet-5-5",
                      "usage": {"input_tokens": 120, "output_tokens": 30}}
    assert rows("SELECT token_group, model, reserved, actual, input_tokens, output_tokens FROM token_ledger") == \
        [("anthropic", "claude-sonnet-5-5", 150, 150, 120, 30)]
    (provider, model, status, request), = events()
    assert (provider, model, status) == ("anthropic", "claude-sonnet-5-5", "ok") and len(request) == 20
    assert runtime.anthropic_status(runtime._db())["used"] == 150  # the production status sees chat usage


def test_anthropic_key_from_production_key_file_and_haiku_has_no_fallback(tmp_path, monkeypatch):
    path = tmp_path / "anthropic.key"
    path.write_text(SECRET)
    monkeypatch.setenv("ANTHROPIC_FALLBACK_KEY_FILE", str(path))
    sent = []
    fake(monkeypatch, lambda req: sent.append((json.loads(req.data), dict(req.headers))) or anthropic_body())
    chat.chat_route("anthropic", HISTORY, model="claude-haiku-5-5", max_output_tokens=2000)
    payload, headers = sent[0]
    assert "fallbacks" not in payload and "system" not in payload and payload["max_tokens"] == 2000
    assert "Anthropic-beta" not in headers and headers["X-api-key"] == SECRET


def test_anthropic_missing_key_never_calls_network():
    with pytest.raises(runtime.Unavailable, match="anthropic_key_unavailable"):
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5")


@pytest.mark.parametrize("code,reason", [(429, "anthropic_http_429"), (529, "anthropic_http_529"),
                                         (402, "anthropic_http_402"), (413, "anthropic_http_413")])
def test_anthropic_availability_codes(monkeypatch, code, reason):
    fake(monkeypatch, lambda req: http_error(req, code))
    with pytest.raises(runtime.Unavailable) as info:
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)
    assert str(info.value) == reason
    assert chat.is_per_request(info.value) is (code == 413)
    assert events()[0][2] == "unavailable"


def test_anthropic_credit_message_and_plain_400(monkeypatch):
    fake(monkeypatch, lambda req: http_error(req, 400, b'{"error":{"message":"Your credit balance is too low"}}'))
    with pytest.raises(runtime.Unavailable, match="anthropic_credit"):
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)
    fake(monkeypatch, lambda req: http_error(req, 400, b'{"error":{"message":"bad field"}}'))
    with pytest.raises(RuntimeError, match="verificar") as info:
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)
    assert not isinstance(info.value, runtime.Unavailable)


def test_anthropic_refusal_and_cutoff_are_per_request_and_still_bill(monkeypatch):
    bodies = [anthropic_body(stop="refusal"), anthropic_body(stop="max_tokens")]
    fake(monkeypatch, lambda req: bodies.pop(0))
    for reason in ("anthropic_refusal", "anthropic_incomplete"):
        with pytest.raises(runtime.Unavailable) as info:
            chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)
        assert str(info.value) == reason and chat.is_per_request(info.value)
    assert len(rows()) == 2


def test_anthropic_network_error(monkeypatch):
    fake(monkeypatch, lambda req: urllib.error.URLError("down"))
    with pytest.raises(runtime.Unavailable, match="anthropic_network"):
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)


# ------------------------------------------------------------------ OpenAI Responses

def responses_handler(calls, status="completed", usage=None):
    def handler(req):
        data = json.loads(req.data)
        calls.append((req.full_url, data))
        assert req.headers["Authorization"] == "Bearer sk-test_chat"
        if req.full_url.endswith("/responses/input_tokens"):
            return {"input_tokens": 40}
        return {"status": status, "model": "gpt-5.6-luna",
                "usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50} if usage is None else usage,
                "output": [{"type": "reasoning"}, {"type": "message", "content": [
                    {"type": "output_text", "text": "quatro"}]}]}
    return handler


def test_responses_input_roles_reserve_and_settle_in_right_group(monkeypatch):
    calls = []
    fake(monkeypatch, responses_handler(calls))
    result = chat.chat_route("api", HISTORY, model="gpt-5.6-luna", system="SYS", key="sk-test_chat",
                             max_output_tokens=500, effort="low")
    assert result == {"text": "quatro", "model": "gpt-5.6-luna", "usage": {"input_tokens": 40, "output_tokens": 10}}
    (count_url, counted), (url, sent) = calls
    assert count_url.endswith("/responses/input_tokens") and url.endswith("/v1/responses")
    assert "max_output_tokens" not in counted and counted["instructions"] == "SYS"
    assert sent["store"] is False and sent["instructions"] == "SYS" and sent["max_output_tokens"] == 500
    assert sent["reasoning"] == {"effort": "low"}
    assert sent["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Oi"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "Olá!"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Quanto é 2+2?"}]}]
    assert rows("SELECT token_group, model, reserved, actual, input_tokens, output_tokens FROM token_ledger") == \
        [("group1", "gpt-5.6-luna", 540, 50, 40, 10)]
    assert runtime.token_status(runtime._db())["groups"]["group1"]["used"] == 50


def test_responses_key_from_env_and_file(tmp_path, monkeypatch):
    calls = []
    fake(monkeypatch, responses_handler(calls))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test_chat")
    chat.chat_route("api", HISTORY, model="gpt-5.6-luna")
    monkeypatch.delenv("OPENAI_API_KEY")
    path = tmp_path / "openai.key"
    path.write_text("# comment\nsk-test_chat\n")
    monkeypatch.setenv("AI_FALLBACK_KEY_FILE", str(path))
    chat.chat_route("api", HISTORY, model="gpt-5.6-luna")
    path.write_text("sk-test_chat sk-other")
    with pytest.raises(runtime.Unavailable, match="paid_key_file_ambiguous"):
        chat.chat_route("api", HISTORY, model="gpt-5.6-luna")
    assert len(calls) == 4


def test_responses_paid_ceiling_blocks_before_generating(monkeypatch):
    calls = []
    fake(monkeypatch, responses_handler(calls))
    with runtime._db() as con:
        con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual) VALUES(?,?,?,?,?)",
                    (runtime._day(), "group1", "gpt-5.6-luna", 2_100_000, 2_100_000))
        con.commit()
    with pytest.raises(runtime.Unavailable, match="paid_daily_token_budget_group1") as info:
        chat.chat_route("api", HISTORY, model="gpt-5.6-luna", key="sk-test_chat")
    assert [url.rsplit("/", 1)[-1] for url, _ in calls] == ["input_tokens"]  # counted, never generated
    assert chat.is_per_request(info.value, "api")


def test_responses_unbudgeted_model_and_incomplete(monkeypatch):
    with pytest.raises(runtime.Unavailable, match="paid_model_without_token_budget"):
        chat.chat_route("api", HISTORY, model="gpt-6-astra", key="sk-test_chat")
    fake(monkeypatch, responses_handler([], status="incomplete"))
    with pytest.raises(runtime.Unavailable, match="chat_incomplete"):
        chat.chat_route("api", HISTORY, model="gpt-5.6-luna", key="sk-test_chat")
    assert rows("SELECT actual FROM token_ledger") == [(50,)]  # tokens were spent, so they are kept


def test_responses_http_codes(monkeypatch):
    fake(monkeypatch, lambda req: http_error(req, 429))
    with pytest.raises(runtime.Unavailable, match="paid_http_429"):
        chat.chat_route("api", HISTORY, model="gpt-5.6-luna", key="sk-test_chat")
    fake(monkeypatch, lambda req: http_error(req, 400))
    with pytest.raises(RuntimeError, match="verificar") as info:
        chat.chat_route("api", HISTORY, model="gpt-5.6-luna", key="sk-test_chat")
    assert not isinstance(info.value, runtime.Unavailable)


# ------------------------------------------------------------------ OpenAI-compatible

def compat_body(content="quatro", finish="stop", usage=True, model="gemini-3.6-flash"):
    body = {"model": model, "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content}}]}
    if usage:
        body["usage"] = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
    return body


def test_gemini_default_base_payload_key_from_env_and_ledger(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini")
    def handler(req):
        data = json.loads(req.data)
        assert req.full_url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert req.headers["Authorization"] == "Bearer fake-gemini"
        assert data["messages"] == [{"role": "system", "content": "SYS"}] + HISTORY
        assert data["model"] == "gemini-3.6-flash" and data["max_tokens"] == 8192  # from providers.json
        return compat_body()
    fake(monkeypatch, handler)
    result = chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", system="SYS")
    assert result == {"text": "quatro", "model": "gemini-3.6-flash", "usage": {"input_tokens": 12, "output_tokens": 3}}
    assert rows("SELECT token_group, model, reserved, actual, input_tokens, output_tokens FROM token_ledger") == \
        [("gemini", "gemini-3.6-flash", 15, 15, 12, 3)]


def test_does_not_touch_production_extra_usage(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq")
    fake(monkeypatch, lambda req: compat_body(model="openai/gpt-oss-120b"))
    chat.chat_route("groq", HISTORY, model="openai/gpt-oss-120b", daily_tokens=100000, daily_requests=10)
    with runtime._db() as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "extra_usage" not in tables


def test_key_file_wins_over_env_and_groq_base(tmp_path, monkeypatch, isolated):
    keyfile = tmp_path / "groq.key"
    keyfile.write_text("﻿from-file\n", encoding="utf-8")
    isolated["groq"]["key_file"] = str(keyfile)
    monkeypatch.setenv("GROQ_API_KEY", "stale-env")
    def handler(req):
        assert req.full_url == "https://api.groq.com/openai/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer from-file"
        return compat_body()
    fake(monkeypatch, handler)
    chat.chat_route("groq", HISTORY, model="openai/gpt-oss-120b")


def test_base_url_for_openrouter_and_nvidia(monkeypatch):
    urls = []
    fake(monkeypatch, lambda req: urls.append((req.full_url, req.headers["Authorization"])) or compat_body())
    chat.chat_route("openrouter", HISTORY, model="vendor/model:free", base_url="https://openrouter.ai/api/v1/", key="k-or")
    chat.chat_route("nvidia", HISTORY, model="meta/llama-3.1-70b", base_url="http://localhost:8082/v1", key="k-nv")
    assert urls == [("https://openrouter.ai/api/v1/chat/completions", "Bearer k-or"),
                    ("http://localhost:8082/v1/chat/completions", "Bearer k-nv")]
    assert {r[0] for r in rows("SELECT token_group FROM token_ledger")} == {"openrouter", "nvidia"}


def test_unknown_provider_without_base_url_is_value_error():
    with pytest.raises(ValueError, match="base_url"):
        chat.chat_route("openrouter", HISTORY, model="m", key="k")


def test_missing_key_is_unavailable_without_network():
    with pytest.raises(runtime.Unavailable, match="chat_key_missing"):
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash")


def test_blocks_content_ignores_thinking(monkeypatch):
    blocks = [{"type": "thinking", "thinking": "hmm secret reasoning"}, {"type": "text", "text": "Qua"},
              {"type": "text", "text": "tro"}]
    fake(monkeypatch, lambda req: compat_body(content=blocks))
    assert chat.chat_route("nvidia", HISTORY, model="m", base_url="http://x/v1", key="k")["text"] == "Quatro"


@pytest.mark.parametrize("code", [401, 402, 403, 404, 413, 429, 500, 503])
def test_compat_availability_codes(monkeypatch, code):
    fake(monkeypatch, lambda req: http_error(req, code))
    with pytest.raises(runtime.Unavailable) as info:
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k")
    assert str(info.value) == f"chat_http_{code}" and chat.is_per_request(info.value) is (code == 413)


def test_compat_400_is_config_error_not_availability(monkeypatch):
    fake(monkeypatch, lambda req: http_error(req, 400, b'{"error":"secret detail"}'))
    with pytest.raises(RuntimeError, match="HTTP 400") as info:
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k")
    assert not isinstance(info.value, runtime.Unavailable) and "secret detail" not in str(info.value)


def test_compat_network_and_bad_body(monkeypatch):
    fake(monkeypatch, lambda req: urllib.error.URLError("down"))
    with pytest.raises(runtime.Unavailable, match="chat_network"):
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k")
    fake(monkeypatch, lambda req: TimeoutError())
    with pytest.raises(runtime.Unavailable, match="chat_network"):
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k")


@pytest.mark.parametrize("body", [compat_body(finish="length"), compat_body(content=""),
                                  compat_body(content=[{"type": "thinking", "thinking": "x"}]), {"choices": []}])
def test_compat_incomplete_or_empty(monkeypatch, body):
    fake(monkeypatch, lambda req: body)
    with pytest.raises(runtime.Unavailable) as info:
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k")
    assert str(info.value) == "chat_incomplete" and chat.is_per_request(info.value)


def test_app_daily_budget_counts_ledger_group_and_adjusts_actual(monkeypatch):
    fake(monkeypatch, lambda req: compat_body())
    kw = dict(model="gemini-3.6-flash", key="k", daily_requests=2, daily_tokens=100000, max_output_tokens=1000)
    chat.chat_route("gemini", HISTORY, **kw)
    assert rows("SELECT reserved, actual FROM token_ledger")[0][1] == 15  # reservation settled to the real usage
    assert rows("SELECT reserved FROM token_ledger")[0][0] > 1000
    chat.chat_route("gemini", HISTORY, **kw)
    with pytest.raises(runtime.Unavailable, match="chat_daily_budget") as info:
        chat.chat_route("gemini", HISTORY, **kw)
    assert chat.is_per_request(info.value)
    assert len(rows()) == 2  # refusal reserved nothing
    # another group is not affected, and the token ceiling works too
    chat.chat_route("groq", HISTORY, model="m", key="k", daily_requests=2)
    with pytest.raises(runtime.Unavailable, match="chat_daily_budget"):
        chat.chat_route("groq", HISTORY, model="m", key="k", daily_tokens=1000, max_output_tokens=2000)


def test_budget_reservation_is_released_when_provider_rejects(monkeypatch):
    fake(monkeypatch, lambda req: http_error(req, 429))
    with pytest.raises(runtime.Unavailable, match="chat_http_429"):
        chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k", daily_requests=1)
    assert rows() == []


def test_no_usage_keeps_reservation(monkeypatch):
    fake(monkeypatch, lambda req: compat_body(usage=False))
    chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k", daily_requests=5, max_output_tokens=500)
    (reserved, actual), = rows("SELECT reserved, actual FROM token_ledger")
    assert actual is None and reserved > 500


def test_daily_limits_rejected_for_paid_routes():
    with pytest.raises(ValueError, match="OpenAI-compat"):
        chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET, daily_tokens=10)


# ------------------------------------------------------------------ arguments, secrets

@pytest.mark.parametrize("messages", [[], "oi", [{"role": "system", "content": "x"}],
                                      [{"role": "user", "content": ""}], [{"role": "user"}],
                                      [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]])
def test_bad_messages(messages):
    with pytest.raises(ValueError):
        chat.chat_route("gemini", messages, model="m", key="k")


def test_bad_model_rejected():
    for model in ("bad model", "", "m;rm", None):
        with pytest.raises(ValueError, match="modelo"):
            chat.chat_route("gemini", HISTORY, model=model, key="k")


def test_secret_and_prompt_never_in_exception_event_or_ledger(monkeypatch):
    secret_prompt = "PROMPT-PRIVADO-123"
    messages = [{"role": "user", "content": secret_prompt}]
    cases = [(429, "anthropic", "claude-sonnet-5-5", SECRET), (400, "anthropic", "claude-sonnet-5-5", SECRET),
             (429, "gemini", "m", SECRET), (400, "gemini", "m", SECRET), (500, "api", "gpt-5.6-luna", SECRET)]
    for code, provider, model, key in cases:
        fake(monkeypatch, lambda req, code=code: http_error(req, code, b'{"error":{"message":"echo ' + SECRET.encode() + b'"}}'))
        with pytest.raises(RuntimeError) as info:
            chat.chat_route(provider, messages, model=model, key=key)
        assert SECRET not in str(info.value) and secret_prompt not in str(info.value)
        assert info.value.__cause__ is None
    with runtime._db() as con:
        dump = repr(con.execute("SELECT * FROM events").fetchall()) + repr(con.execute("SELECT * FROM token_ledger").fetchall())
    assert SECRET not in dump and secret_prompt not in dump and len(events()) == 3  # only Unavailable is logged; config errors raise


def test_caller_connection_is_used_and_left_open(monkeypatch):
    fake(monkeypatch, lambda req: compat_body())
    con = runtime._db()
    chat.chat_route("gemini", HISTORY, model="gemini-3.6-flash", key="k", con=con)
    assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1  # still open
    con.close()


# ------------------------------------------------------------------ cooldown

def test_cooldown_set_until_clear_and_expiry():
    assert chat.cooldown_until("gemini") is None
    before = time.time()
    until = chat.set_cooldown("gemini")
    assert before + 299 <= until <= time.time() + 301 and chat.cooldown_until("gemini") == until
    assert chat.cooldown_until("groq") is None
    chat.clear_cooldown("gemini")
    assert chat.cooldown_until("gemini") is None
    chat.set_cooldown("gemini", 0.05)
    time.sleep(0.1)
    assert chat.cooldown_until("gemini") is None
    chat.clear_cooldown("never-set")  # no error
    with pytest.raises(ValueError):
        chat.set_cooldown("gemini", 0)


def test_complete_respects_a_cooldown_written_by_set_cooldown(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "_anthropic", lambda *a: calls.append("anthropic") or "from anthropic")
    monkeypatch.setattr(runtime, "_codex", lambda *a: calls.append("codex") or "from codex")
    def cli():
        calls.append("cli")
        raise runtime.Unavailable("quota")
    chat.set_cooldown("claude")
    chat.set_cooldown("anthropic")
    assert runtime.complete("input", cwd=tmp_path, primary=cli) == "from codex"
    assert calls == ["codex"]  # CLI and Claude API were skipped
    chat.clear_cooldown("anthropic")
    chat.clear_cooldown("claude")
    assert runtime.complete("input", cwd=tmp_path, primary=cli) == "from anthropic"
    assert calls == ["codex", "anthropic"]  # the Claude API is the first route


def test_complete_cooldown_is_visible_to_the_chat_layer(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_anthropic", lambda *a: (_ for _ in ()).throw(runtime.Unavailable("anthropic_http_529")))
    monkeypatch.setattr(runtime, "_codex", lambda *a: "from codex")
    runtime.complete("input", cwd=tmp_path, primary=lambda: (_ for _ in ()).throw(runtime.Unavailable("quota")))
    assert chat.cooldown_until("anthropic") is not None and chat.cooldown_until("claude") is not None


def test_is_per_request_mirrors_complete():
    per_request = [runtime.Unavailable(r) for r in ("anthropic_refusal", "anthropic_incomplete", "anthropic_http_413",
                                                    "chat_incomplete", "chat_http_413", "chat_daily_budget")]
    assert all(chat.is_per_request(e) for e in per_request)
    assert not any(chat.is_per_request(runtime.Unavailable(r)) for r in
                   ("anthropic_http_529", "chat_http_429", "chat_network", "chat_key_missing", "chat_http_402"))
    assert chat.is_per_request(runtime.Unavailable("paid_http_429"), "api")


# ------------------------------------------------------------------ User-Agent (Groq/Cloudflare 1010)

def test_user_agent_is_sent_in_all_three_formats(monkeypatch):
    agents = []
    def handler(req):
        agents.append(req.get_header("User-agent"))
        if req.full_url == runtime.ANTHROPIC_URL:
            return anthropic_body()
        if "/responses" in req.full_url:
            return responses_handler([])(req)
        return compat_body()
    fake(monkeypatch, handler)
    chat.chat_route("anthropic", HISTORY, model="claude-sonnet-5-5", key=SECRET)
    chat.chat_route("api", HISTORY, model="gpt-5.6-luna", key="sk-test_chat")  # count + responses
    chat.chat_route("groq", HISTORY, model="openai/gpt-oss-120b", key="k")
    assert chat.USER_AGENT == "ai-fallback/1.0 (+ai-cockpit)"
    assert agents == [chat.USER_AGENT] * 4
    assert not any(a.startswith("Python-urllib") for a in agents)


def test_extras_post_sends_the_user_agent(monkeypatch):
    seen = []
    monkeypatch.setattr(runtime.urllib.request, "urlopen",
                        lambda req, timeout=None: seen.append(req) or Response({"ok": 1}))
    assert extras._post("https://api.groq.com/openai/v1/chat/completions", {"a": 1},
                        {"Authorization": "Bearer k"}, 30) == {"ok": 1}
    assert seen[0].get_header("User-agent") == chat.USER_AGENT
    assert seen[0].get_header("Authorization") == "Bearer k" and seen[0].get_header("Content-type") == "application/json"
