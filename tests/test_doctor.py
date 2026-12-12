import json
import subprocess
import sys

import pytest

from cockpit import backends, doctor
from cockpit import config as cfgmod
from cockpit.__main__ import main


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def cfg():
    return cfgmod.load_config()


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, c in cfgmod.load_config()["backends"].items():
        if "key_file" not in c:
            continue  # backend de CLI: login de assinatura, sem arquivo de chave
        (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())


def fake_route(text="OK", record=None):
    def fake(provider, messages, **kwargs):
        if record is not None:
            record.append({"provider": provider, "messages": messages, **kwargs})
        return {"text": text, "model": "m", "usage": {"input_tokens": 4, "output_tokens": 2}}
    return fake


def test_status_shape(cfg, all_keys):
    status = doctor.status(cfg)
    assert sorted(status) == sorted(["anthropic", "api", "claude_code", "codex", "gemini",
                                     "groq", "openrouter", "nvidia", "claude_code_fcc", "fcc"])
    cli = status["claude_code"]
    assert cli["key"]["source"] == "assinatura" and cli["paid"] is False
    one = status["groq"]
    assert one == {"enabled": True, "paid": False, "model": "openai/gpt-oss-120b",
                   "key": {"configured": True, "source": "file"}, "available": [True, ""]}
    assert status["anthropic"]["paid"] is True
    assert "secret-" not in json.dumps(status)


def test_status_without_keys(cfg):
    status = doctor.status(cfg)
    assert status["gemini"]["key"] == {"configured": False, "source": None}
    assert status["gemini"]["available"] == [False, "sem chave"]


def test_probe_skip_without_key(cfg):
    assert doctor.probe("gemini", cfg) == (False, "SKIP sem chave")


def test_probe_skip_disabled(cfg, all_keys):
    cfg["backends"]["gemini"]["enabled"] = False
    assert doctor.probe("gemini", cfg) == (False, "SKIP desligado")


def test_probe_unknown(cfg):
    ok, msg = doctor.probe("zzz", cfg)
    assert not ok and msg.startswith("FAIL")


@pytest.mark.parametrize("text", ["OK", "ok.", " OK\n", "Ok."])
def test_probe_pass(cfg, all_keys, monkeypatch, text):
    seen = []
    monkeypatch.setattr(backends.layer, "chat_route", fake_route(text, seen))
    ok, msg = doctor.probe("gemini", cfg)
    assert ok and msg.startswith("PASS")
    call = seen[0]
    assert call["messages"] == [{"role": "user", "content": "Reply with exactly OK."}]
    assert call["max_output_tokens"] == doctor.PROBE_MAX_OUTPUT
    assert call["key"] == "secret-gemini-0123456789"
    assert "effort" not in call


def test_probe_api_uses_low_effort(cfg, all_keys, monkeypatch):
    seen = []
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("OK", seen))
    assert doctor.probe("api", cfg)[0]
    assert seen[0]["effort"] == "low"


def test_probe_wrong_answer_fails_without_body(cfg, all_keys, monkeypatch):
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("Sure! secret-gemini-0123456789 here"))
    ok, msg = doctor.probe("gemini", cfg)
    assert not ok and msg.startswith("FAIL")
    assert "Sure" not in msg and "secret" not in msg


def test_probe_unavailable_and_runtime_error(cfg, all_keys, monkeypatch):
    def unavailable(provider, messages, **kwargs):
        raise backends.Unavailable("chat_http_402")

    monkeypatch.setattr(backends.layer, "chat_route", unavailable)
    assert doctor.probe("gemini", cfg) == (False, "FAIL indisponível: chat_http_402")

    def broken(provider, messages, **kwargs):
        raise RuntimeError("Provedor gemini HTTP 400; verificar configuração")

    monkeypatch.setattr(backends.layer, "chat_route", broken)
    ok, msg = doctor.probe("gemini", cfg)
    assert not ok and msg.startswith("FAIL configuração")


def test_probe_openrouter_model_gone(cfg, all_keys, monkeypatch):
    ids = ["a/x:free", "b/y", "c/z:free", "d:free", "e:free", "f:free", "g:free"]
    monkeypatch.setattr(doctor, "_list_models", lambda timeout=30: ids)
    called = []
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("OK", called))
    ok, msg = doctor.probe("openrouter", cfg)
    assert not ok
    assert "modelo saiu do /models" in msg
    listed = msg.split("atuais: ")[1].split(", ")
    assert listed == ["a/x:free", "c/z:free", "d:free", "e:free", "f:free"]
    assert "g:free" not in msg
    assert called == []


def test_probe_openrouter_model_present(cfg, all_keys, monkeypatch):
    monkeypatch.setattr(doctor, "_list_models", lambda timeout=30: [cfg["backends"]["openrouter"]["model"]])
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("OK"))
    assert doctor.probe("openrouter", cfg)[0]


def test_probe_openrouter_models_unreachable(cfg, all_keys, monkeypatch):
    def down(timeout=30):
        raise OSError("sem rede")
    monkeypatch.setattr(doctor, "_list_models", down)
    ok, msg = doctor.probe("openrouter", cfg)
    assert not ok and msg.startswith("FAIL")


def test_main_status_prints_json(all_keys, capsys):
    assert main(["doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["gemini"]["available"] == [True, ""]


def test_main_probe_all_exit_codes(all_keys, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_list_models", lambda timeout=30: [cfgmod.load_config()["backends"]["openrouter"]["model"]])
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("OK"))
    assert main(["doctor", "--probe", "all"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 6 and all(": PASS" in line for line in lines)
    monkeypatch.setattr(backends.layer, "chat_route", fake_route("no"))
    assert main(["doctor", "--probe", "groq"]) == 1


def test_main_probe_skip_is_not_failure(capsys):
    assert main(["doctor", "--probe", "gemini"]) == 0
    assert "SKIP sem chave" in capsys.readouterr().out


def test_module_entrypoint_runs(tmp_path):
    result = subprocess.run([sys.executable, "-m", "cockpit", "doctor"], capture_output=True, text=True,
                            encoding="utf-8", cwd=str(cfgmod.paths.project_root()),
                            env={**__import__("os").environ, "COCKPIT_DATA_DIR": str(tmp_path / "d"),
                                 "AI_FALLBACK_STATE_DIR": str(tmp_path / "s")})
    assert result.returncode == 0
    assert "anthropic" in json.loads(result.stdout)
