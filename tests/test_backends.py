import copy
import time

import pytest

from cockpit import backends, config as cfgmod, keys

IDS = ["anthropic", "api", "gemini", "groq", "openrouter", "nvidia"]


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    """Estado da camada em pasta temporária: nunca toca state/runtime.sqlite3 real."""
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def cfg():
    return cfgmod.load_config()


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, cfg_ in cfgmod.load_config()["backends"].items():
        if "key_file" not in cfg_:
            continue  # backend de CLI: login de assinatura, sem arquivo de chave
        name = cfg_["key_file"].split("/")[-1]
        (secrets / name).write_bytes(f"secret-{backend_id}-0123456789".encode())
    return secrets


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake(provider, messages, **kwargs):
        seen.append({"provider": provider, "messages": copy.deepcopy(messages), **kwargs})
        return {"text": "olá", "model": "m-real", "usage": {"input_tokens": 3, "output_tokens": 1}}

    monkeypatch.setattr(backends.layer, "chat_route", fake)
    return seen


def make(cfg, backend_id):
    return backends.make_backend(backend_id, cfg["backends"][backend_id])


def chat_with_history():
    return {"id": "c1", "messages": [
        {"role": "user", "content": "oi", "ts": 1, "backend": "x"},
        {"role": "assistant", "content": "tudo bem?", "ts": 2, "tokens": 5},
    ]}


def test_load_backends_six_http_and_two_cli(cfg):
    loaded = backends.load_backends(cfg)
    assert sorted(loaded) == sorted([*IDS, "claude_code", "codex", "claude_code_fcc", "fcc"])
    assert loaded["claude_code_fcc"].kind == "cli" and loaded["claude_code_fcc"].cooldown_id == "claude_fcc"
    assert isinstance(loaded["fcc"], backends.FccChatBackend) and loaded["fcc"].cooldown_id == "fcc"
    assert loaded["claude_code"].kind == "cli" and loaded["claude_code"].cooldown_id == "claude"
    assert loaded["codex"].kind == "cli" and loaded["codex"].cooldown_id == "codex"
    assert isinstance(loaded["anthropic"], backends.AnthropicBackend)
    assert isinstance(loaded["api"], backends.OpenAIBackend)
    for bid in ("gemini", "groq", "openrouter", "nvidia"):
        assert isinstance(loaded[bid], backends.OpenAICompatBackend)


def test_load_backends_skips_unimplemented_cli_and_make_rejects_it(cfg):
    cfg["backends"]["claude-code"] = {"kind": "cli", "enabled": True}
    assert "claude-code" not in backends.load_backends(cfg)
    with pytest.raises(ValueError):
        backends.make_backend("claude-code", cfg["backends"]["claude-code"])
    with pytest.raises(ValueError):
        backends.make_backend("x", {"kind": "ftp"})


@pytest.mark.parametrize("backend_id", IDS)
def test_send_builds_request_and_events(cfg, all_keys, calls, backend_id):
    backend = make(cfg, backend_id)
    chat = chat_with_history()
    before = copy.deepcopy(chat)
    events = list(backend.send(chat, "e agora?"))
    assert chat == before  # o dict da conversa não é tocado
    call = calls[0]
    c = cfg["backends"][backend_id]
    assert call["provider"] == backend_id
    assert call["model"] == c["model"]
    assert call["key"] == f"secret-{backend_id}-0123456789"
    assert call["system"] is None
    assert call["messages"] == [
        {"role": "user", "content": "oi"},
        {"role": "assistant", "content": "tudo bem?"},
        {"role": "user", "content": "e agora?"},
    ]
    assert call.get("max_output_tokens") == c.get("max_output_tokens")
    if backend_id in ("anthropic", "api"):
        for field in ("base_url", "daily_tokens", "daily_requests"):
            assert field not in call
    else:
        assert call["base_url"] == c["base_url"]
        for field in ("daily_tokens", "daily_requests"):
            assert call.get(field) == c.get(field)
    assert events == [
        {"type": "delta", "text": "olá"},
        {"type": "done", "text": "olá", "model": "m-real",
         "usage": {"input_tokens": 3, "output_tokens": 1}, "backend": backend_id},
    ]


def test_send_empty_chat_only_new_message(cfg, all_keys, calls):
    list(make(cfg, "gemini").send({"messages": []}, "primeira"))
    assert calls[0]["messages"] == [{"role": "user", "content": "primeira"}]


def test_send_does_not_leak_key_into_events(cfg, all_keys, calls):
    events = list(make(cfg, "groq").send({"messages": []}, "x"))
    assert "secret-groq" not in repr(events)


def test_available_ok(cfg, all_keys):
    assert make(cfg, "gemini").available() == (True, "")


@pytest.mark.parametrize("backend_id", IDS)
def test_available_without_key(cfg, backend_id):
    assert make(cfg, backend_id).available() == (False, "sem chave")


def test_available_disabled(cfg, all_keys):
    cfg["backends"]["groq"]["enabled"] = False
    assert make(cfg, "groq").available() == (False, "desligado")


def test_available_paused_until_hhmm(cfg, all_keys):
    until = backends.layer.set_cooldown("gemini", 600)
    ok, reason = make(cfg, "gemini").available()
    assert ok is False
    assert reason == "em pausa até " + time.strftime("%H:%M", time.localtime(until))
    backends.layer.clear_cooldown("gemini")
    assert make(cfg, "gemini").available() == (True, "")


def test_available_never_raises(cfg, all_keys, monkeypatch):
    def boom(provider, **kwargs):
        raise OSError("disco")
    monkeypatch.setattr(backends.layer, "cooldown_until", boom)
    ok, reason = make(cfg, "gemini").available()
    assert ok is False and reason


def test_groq_big_request_refused_before_network(cfg, all_keys, calls):
    chat = {"messages": [{"role": "user", "content": "a" * 30000},
                         {"role": "assistant", "content": "b" * 100}]}
    before = copy.deepcopy(chat)
    with pytest.raises(backends.Unavailable) as info:
        list(make(cfg, "groq").send(chat, "mais"))
    assert str(info.value) == "request_too_large"
    assert calls == []
    assert chat == before
    assert backends.is_per_request(info.value, "groq") is True


def test_groq_small_request_goes_through(cfg, all_keys, calls):
    list(make(cfg, "groq").send({"messages": []}, "curto"))
    assert len(calls) == 1


def test_estimate_formula(cfg):
    groq = make(cfg, "groq")  # max_output_tokens 4096
    history = [{"role": "user", "content": "x" * 300}]
    assert groq.estimate_request_tokens(history) == 100 + 4096 + 256
    assert groq.estimate_request_tokens(history, "y" * 4) == 2 + 100 + 4096 + 256  # ceil(304/3)=102


def test_estimate_boundary(cfg, all_keys, calls):
    groq = make(cfg, "groq")
    room = (8000 - 4096 - 256) * 3  # caracteres que cabem exatamente
    list(groq.send({"messages": []}, "z" * room))
    with pytest.raises(backends.Unavailable):
        list(groq.send({"messages": []}, "z" * (room + 1)))


def test_no_limit_means_no_local_refusal(cfg, all_keys, calls):
    list(make(cfg, "gemini").send({"messages": []}, "z" * 500000))
    assert len(calls) == 1


def test_is_per_request_adds_to_layer(cfg):
    assert backends.is_per_request(backends.Unavailable("chat_http_429"), "groq") is False
    assert backends.is_per_request(backends.Unavailable("chat_http_413"), "groq") is True
    assert backends.is_per_request(backends.Unavailable("request_too_large")) is True
    assert backends.is_per_request(RuntimeError("request_too_large"), "groq") is False


def test_runtime_error_passes_through(cfg, all_keys, monkeypatch):
    def fake(provider, messages, **kwargs):
        raise RuntimeError("Provedor gemini HTTP 400; verificar configuração")
    monkeypatch.setattr(backends.layer, "chat_route", fake)
    with pytest.raises(RuntimeError) as info:
        list(make(cfg, "gemini").send({"messages": []}, "x"))
    assert not isinstance(info.value, backends.Unavailable)


def test_unavailable_from_layer_passes_through(cfg, all_keys, monkeypatch):
    def fake(provider, messages, **kwargs):
        raise backends.Unavailable("chat_http_429")
    monkeypatch.setattr(backends.layer, "chat_route", fake)
    with pytest.raises(backends.Unavailable) as info:
        list(make(cfg, "gemini").send({"messages": []}, "x"))
    assert str(info.value) == "chat_http_429"


def test_import_does_not_install_global_opener():
    """Importar cockpit.backends não mexe no urllib do processo (o servidor da 1.6 divide o processo)."""
    import subprocess
    import sys
    code = ("import sys, urllib.request; sys.path.insert(0, '.'); "
            "import cockpit.backends as b; "
            "assert urllib.request._opener is None, 'opener global instalado'; "
            "assert isinstance(b.layer.USER_AGENT, str) and b.layer.USER_AGENT; print('ok')")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=str(cfgmod.paths.project_root()))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_real_layer_wiring_with_fake_urlopen(cfg, all_keys, monkeypatch):
    """Sem fingir chat_route: a camada real monta a URL e o corpo certos para o groq."""
    import io
    import json
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data)
        return Resp(json.dumps({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode())

    monkeypatch.setattr(backends.layer.urllib.request, "urlopen", fake_urlopen)
    events = list(make(cfg, "groq").send({"messages": []}, "oi"))
    assert seen["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert seen["auth"] == "Bearer secret-groq-0123456789"
    assert seen["body"]["model"] == "openai/gpt-oss-120b"
    assert seen["body"]["max_tokens"] == 4096
    assert events[-1]["usage"] == {"input_tokens": 5, "output_tokens": 1}
    assert keys.known_secrets()  # a chave lida ficou registrada para mascarar no log
