import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

spec = importlib.util.spec_from_file_location("runtime", Path(__file__).parents[1] / "runtime.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AI_FALLBACK_ENABLED", raising=False)
    monkeypatch.setattr(r, "_codex", lambda *a: pytest.fail("Unexpected real Codex call"))
    monkeypatch.setattr(r, "_api", lambda *a: pytest.fail("Unexpected real API call"))
    monkeypatch.setattr(r, "_anthropic", lambda *a: pytest.fail("Unexpected real Claude API call"))
    for name in ("AI_FALLBACK_FREE_ONLY", "ANTHROPIC_FALLBACK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "0")  # these tests cover the subscription routes; Claude API tests set it to 1


def unavailable():
    raise r.Unavailable("quota")


@pytest.mark.parametrize("tier,model", [("haiku", "luna"), ("sonnet", "terra"),
                                      ("opus", "sol"), ("fable", "astra")])
def test_mapping(tier, model):
    assert r.tier_model(tier)[0].endswith(model)
    assert r.tier_model("inherit", tier) == r.tier_model(tier)


def test_primary_success(tmp_path):
    assert r.complete("input", cwd=tmp_path, primary=lambda: "ok") == "ok"


def test_checkpoint_restarts_only_failed_unit(tmp_path):
    assert r.checkpointed("block1", tmp_path, lambda: '{"ok": 1}', json.loads)
    with pytest.raises(r.Unavailable):
        r.checkpointed("block2", tmp_path, unavailable, json.loads)
    assert r.checkpointed("block1", tmp_path, lambda: pytest.fail("replayed completed block"), json.loads)
    assert r.checkpointed("block2", tmp_path, lambda: '{"ok": 2}', json.loads)


def test_invalid_result_not_checkpointed(tmp_path):
    with pytest.raises(ValueError):
        r.checkpointed("block", tmp_path, lambda: "truncated", json.loads)
    assert not list(tmp_path.glob("*.json"))


def test_unknown_error_does_not_spend(tmp_path):
    def broken():
        raise RuntimeError("invalid argument")
    with pytest.raises(RuntimeError, match="invalid argument"):
        r.complete("input", cwd=tmp_path, primary=broken)


def test_subscription_then_paid(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "1")
    calls = []
    def anthropic(*args):
        calls.append("anthropic")
        raise r.Unavailable("anthropic_http_429")
    monkeypatch.setattr(r, "_anthropic", anthropic)
    def codex(*args):
        calls.append("codex")
        raise r.Unavailable("quota")
    def paid(*args):
        calls.append("api")
        return "result"
    monkeypatch.setattr(r, "_codex", codex)
    monkeypatch.setattr(r, "_api", paid)
    assert r.complete("input", cwd=tmp_path, primary=unavailable) == "result"
    assert calls == ["anthropic", "codex", "api"]
    calls.clear()
    assert r.complete("next", cwd=tmp_path, primary=lambda: pytest.fail("cooldown")) == "result"
    assert calls == ["api"]


def test_agent_prompt_and_image_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "0")
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "translate.md").write_text("---\nmodel: haiku\n---\nKeep IDs and colours.")
    def codex(prompt, model, effort, images, cwd, timeout):
        assert "Keep IDs and colours." in prompt and "original" in prompt
        assert model == "gpt-5.6-luna"
        assert images == ("frame.png",)
        return "done"
    monkeypatch.setattr(r, "_codex", codex)
    assert r.complete("original", cwd=tmp_path, agent="translate", images=("frame.png",), primary=unavailable) == "done"


def test_reservation_survives_crash_and_enforces_daily(monkeypatch):
    with r._db() as con:
        r._reserve(con, "gpt-5.6-sol", 200_000, 10_000)
        with pytest.raises(r.Unavailable, match="daily"):
            r._reserve(con, "gpt-5.6-sol", 10_000, 1000)
    with r._db() as con:
        assert con.execute("SELECT COUNT(*) FROM token_ledger").fetchone()[0] == 1


def test_parallel_budget_is_atomic(monkeypatch):
    initial = r._db()
    initial.close()
    def reserve(_):
        con = r._db()
        try:
            r._reserve(con, "gpt-5.6-sol", 200_000, 10_000)
            return True
        except r.Unavailable:
            return False
        finally:
            con.close()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(reserve, range(8))) == 1


def test_subprocess_never_inherits_paid_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("CODEX_API_KEY", "secret")
    def run(cmd, **kwargs):
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "CODEX_API_KEY" not in kwargs["env"]
        assert kwargs["shell"] is False
        return subprocess.CompletedProcess(cmd, 0, "ok", "")
    monkeypatch.setattr(r.subprocess, "run", run)
    assert r.claude("input", cwd=tmp_path) == "ok"


def test_zero_exit_quota_is_not_success(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_ANTHROPIC", "0")
    monkeypatch.setattr(r, "_codex", lambda *a: "ok")
    assert r.complete("input", cwd=tmp_path, primary=lambda: "You've hit your limit") == "ok"


def test_api_payload_image_and_no_secret_logs(tmp_path, monkeypatch):
    # Load original function, while other tests prohibit accidental live calls.
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    key = tmp_path / "key.txt"
    key.write_text("sk-test-secret")
    monkeypatch.setenv("AI_FALLBACK_KEY_FILE", str(key))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    img = tmp_path / "frame.png"
    img.write_bytes(b"image-data")
    class Response:
        def __init__(self, counted=False): self.counted = counted
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self):
            if self.counted:
                return b'{"input_tokens": 123}'
            return json.dumps({"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}).encode()
    def urlopen(req, **kw):
        data = json.loads(req.data)
        assert data["model"] == "gpt-5.6-terra"
        assert data["input"][0]["content"][1]["image_url"].startswith("data:image/png;base64,")
        assert "sk-test" not in req.data.decode()
        return Response(req.full_url.endswith("input_tokens"))
    monkeypatch.setattr(fresh.urllib.request, "urlopen", urlopen)
    with fresh._db() as con:
        assert fresh._api("input", "gpt-5.6-terra", "high", (img,), 60, con) == "ok"


def test_shared_group_and_independent_second_group():
    with r._db() as con:
        r._reserve(con, "gpt-5.6-terra", 2_000_000, 100_000)
        with pytest.raises(r.Unavailable, match="group1"):
            r._reserve(con, "gpt-5.6-luna", 1, 1)
        r._reserve(con, "gpt-5.6-sol", 219_999, 1)
        with pytest.raises(r.Unavailable, match="group2"):
            r._reserve(con, "gpt-5.6-sol", 0, 1)


def test_reconcile_cache_reasoning_and_idempotency():
    with r._db() as con:
        rid = r._reserve(con, "gpt-5.6-sol", 2000, 1000)
        usage = {"input_tokens": 2000, "output_tokens": 200, "total_tokens": 2200,
                 "input_tokens_details": {"cached_tokens": 1000},
                 "output_tokens_details": {"reasoning_tokens": 150}}
        r._settle(con, rid, usage)
        r._settle(con, rid, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        group = r.token_status(con)["groups"]["group2"]
        assert group == {"limit": 220000, "used": 2200, "reserved": 0, "remaining": 217800}


@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": -1},
    {"input_tokens": 20, "output_tokens": 10, "total_tokens": 1}])
def test_unknown_usage_keeps_reservation(usage):
    with r._db() as con:
        rid = r._reserve(con, "gpt-5.6-luna", 100, 200)
        r._settle(con, rid, usage)
        assert r.token_status(con)["groups"]["group1"]["reserved"] == 300


def test_new_day_and_late_settlement(monkeypatch):
    monkeypatch.setattr(r, "_day", lambda: "2026-09-11")
    with r._db() as con:
        rid = r._reserve(con, "gpt-5.6-sol", 219000, 1000)
        monkeypatch.setattr(r, "_day", lambda: "2026-09-12")
        assert r.token_status(con)["groups"]["group2"]["remaining"] == 220000
        r._settle(con, rid, {"input_tokens": 219000, "output_tokens": 10, "total_tokens": 219010})
        assert r.token_status(con)["groups"]["group2"]["remaining"] == 220000


def test_unbudgeted_model_and_legacy_usage_blocked():
    with r._db() as con:
        with pytest.raises(r.Unavailable, match="without_token"):
            r._reserve(con, "gpt-6-astra", 1, 1)
        con.execute("INSERT INTO paid VALUES(?,?)", (r._day(), 0.5))
        con.commit()
        with pytest.raises(r.Unavailable, match="legacy"):
            r._reserve(con, "gpt-5.6-luna", 1, 1)


def test_api_settles_incomplete_responses(tmp_path, monkeypatch):
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setattr(fresh, "_post_api", lambda endpoint, *args:
        {"input_tokens": 10} if endpoint.endswith("input_tokens") else
        {"status": "incomplete", "usage": {"input_tokens": 10, "output_tokens": 256, "total_tokens": 266}})
    with fresh._db() as con:
        with pytest.raises(RuntimeError, match="não concluiu"):
            fresh._api("input", "gpt-5.6-sol", "low", (), 30, con)
        assert fresh.token_status(con)["groups"]["group2"]["used"] == 266


def _store_copy(root, name):
    exe = root / name / "app" / "resources" / "codex.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return exe


def test_codex_exe_picks_newest_store_copy_when_not_on_path(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_FALLBACK_CODEX_EXE", raising=False)
    monkeypatch.setattr(r.shutil, "which", lambda name: None)
    monkeypatch.setattr(r, "WINDOWSAPPS", tmp_path)
    _store_copy(tmp_path, "OpenAI.Codex_26.1103.4239.0_x64__2p2nqsd0c76g0")
    newest = _store_copy(tmp_path, "OpenAI.Codex_26.1103.7773.0_x64__2p2nqsd0c76g0")
    _store_copy(tmp_path, "OpenAI.Codex_26.999.99999.0_x64__2p2nqsd0c76g0")
    (tmp_path / "OpenAI.Codex_27.1.1.0_x64__broken").mkdir()  # no codex.exe inside
    assert r.codex_exe() == str(newest)


def test_codex_exe_prefers_override_then_path(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "WINDOWSAPPS", tmp_path)
    _store_copy(tmp_path, "OpenAI.Codex_26.1103.7773.0_x64__x")
    monkeypatch.setattr(r.shutil, "which", lambda name: r"C:\bin\codex.exe")
    monkeypatch.setenv("AI_FALLBACK_CODEX_EXE", r"D:\custom\codex.exe")
    assert r.codex_exe() == r"D:\custom\codex.exe"
    monkeypatch.delenv("AI_FALLBACK_CODEX_EXE")
    assert r.codex_exe() == r"C:\bin\codex.exe"


def test_codex_exe_without_any_copy_keeps_plain_name(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_FALLBACK_CODEX_EXE", raising=False)
    monkeypatch.setattr(r.shutil, "which", lambda name: None)
    monkeypatch.setattr(r, "WINDOWSAPPS", tmp_path / "missing")
    assert r.codex_exe() == "codex"


def test_cli_env_drops_ai_memory_key(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "x")
    assert "LLM_API_KEY" not in r._env()
