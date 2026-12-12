import json
from pathlib import Path
import sys
from contextlib import closing

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))
from ai_fallback import extras, runtime


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini")
    cfg = extras.config()
    for entry in cfg.values():
        entry["enabled"] = True
        entry["key_file"] = ""  # never read a real key from ~/.secrets in tests
    monkeypatch.setattr(extras, "config", lambda: cfg)
    monkeypatch.setattr(extras, "_post", lambda *a: pytest.fail("Unexpected network"))
    monkeypatch.setattr(runtime, "_anthropic", lambda *a: (_ for _ in ()).throw(runtime.Unavailable("anthropic_http_429")))
    return cfg


def test_groq_complete_and_token_settlement(setup, monkeypatch):
    def post(url, payload, headers, timeout):
        assert url == "https://api.groq.com/openai/v1/chat/completions"
        assert payload["messages"][0]["content"] == "translate"
        assert headers["Authorization"] == "Bearer fake-groq"
        return {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
                "usage": {"total_tokens": 21}}
    monkeypatch.setattr(extras, "_post", post)
    with closing(runtime._db()) as con:
        assert extras.call("groq", "translate", "gpt-5.6-luna", (), 30, con) == "done"
        assert con.execute("SELECT actual FROM extra_usage").fetchone()[0] == 21


def test_gemini_image_and_incomplete_are_not_success(setup, tmp_path, monkeypatch):
    image = tmp_path / "sheet.png"
    image.write_bytes(b"png")
    def post(url, payload, headers, timeout):
        assert headers == {"x-goog-api-key": "fake-gemini"}
        assert payload["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
        if url.endswith(":countTokens"):
            return {"totalTokens": 100}
        return {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "partial"}]}}],
                "usageMetadata": {"totalTokenCount": 130}}
    monkeypatch.setattr(extras, "_post", post)
    with closing(runtime._db()) as con:
        with pytest.raises(runtime.Unavailable, match="incomplete"):
            extras.call("gemini", "describe", "gpt-5.6-terra", (image,), 30, con)
        assert con.execute("SELECT actual FROM extra_usage").fetchone()[0] == 130


def test_groq_skips_images_and_unapproved_levels(setup):
    with closing(runtime._db()) as con:
        with pytest.raises(runtime.Unavailable, match="text_only"):
            extras.call("groq", "prompt", "gpt-5.6-luna", ("image.png",), 30, con)
        with pytest.raises(runtime.Unavailable, match="level"):
            extras.call("gemini", "prompt", "gpt-6-astra", (), 30, con)


def test_missing_key_does_not_send_openai_key(setup, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-groq")
    with closing(runtime._db()) as con:
        with pytest.raises(runtime.Unavailable, match="key_missing"):
            extras.call("groq", "prompt", "gpt-5.6-luna", (), 30, con)


def test_extra_daily_requests_survive_restart(setup):
    setup["groq"]["daily_requests"] = 1
    with closing(runtime._db()) as con:
        extras._reserve(con, "groq", setup["groq"], 100)
    with closing(runtime._db()) as con:
        with pytest.raises(runtime.Unavailable, match="budget"):
            extras._reserve(con, "groq", setup["groq"], 100)


def test_full_chain_after_openai_exhaustion(setup, monkeypatch, tmp_path):
    seen = []
    def fail(*args, **kwargs):
        raise runtime.Unavailable("quota")
    monkeypatch.setattr(runtime, "_codex", fail)
    monkeypatch.setattr(runtime, "_api", fail)
    def call(provider, *args):
        seen.append(provider)
        if provider == "gemini":
            raise runtime.Unavailable("quota")
        return "done"
    monkeypatch.setattr(extras, "call", call)
    assert runtime.complete("input", cwd=tmp_path, primary=fail) == "done"
    assert seen == ["gemini", "groq"]


def test_key_file_wins_over_stale_env(setup, tmp_path, monkeypatch):
    key = tmp_path / "gemini.key"
    key.write_text(chr(0xFEFF) + "file-gemini" + chr(10), encoding="utf-8")
    setup["gemini"]["key_file"] = str(key)
    seen = []
    def post(url, payload, headers, timeout):
        seen.append(headers["x-goog-api-key"])
        if url.endswith(":countTokens"):
            return {"totalTokens": 5}
        return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "OK"}]}}]}
    monkeypatch.setattr(extras, "_post", post)
    with closing(runtime._db()) as con:
        assert extras.call("gemini", "p", "gpt-5.6-luna", (), 30, con) == "OK"
    assert set(seen) == {"file-gemini"}
    setup["gemini"]["key_file"] = str(tmp_path / "missing.key")  # unreadable file -> env
    seen.clear()
    with closing(runtime._db()) as con:
        extras.call("gemini", "p", "gpt-5.6-luna", (), 30, con)
    assert set(seen) == {"fake-gemini"}


def test_http_402_is_unavailable(monkeypatch):
    import io, urllib.error
    def boom(*a, **k):
        raise urllib.error.HTTPError("u", 402, "Payment Required", {}, io.BytesIO(b""))
    monkeypatch.setattr(extras.urllib.request, "urlopen", boom)
    with pytest.raises(runtime.Unavailable, match="402"):
        extras._post("https://x", {}, {}, 5)
