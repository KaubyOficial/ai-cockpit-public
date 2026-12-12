"""Story 2.3 — FCC: subir/parar/estado do proxy, `claude_code_fcc` e o chat `fcc`.

Tudo com o `fcc-server` falso (`fake_fcc.py`) e o `claude` falso (`fake_claude.py`): nenhum
teste aqui toca provedor, rede externa ou o FCC do dono (a porta é sempre uma livre
sorteada). A chamada real, com NVIDIA NIM por trás, fica em `test_fcc_real.py`.
"""
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cockpit import backends, chain, chats, cli_backends, doctor, fcc, procs
from cockpit import config as cfgmod
from cockpit.__main__ import main
from cockpit.backends import FCC_DOWN, Unavailable

FAKE_FCC = str(Path(__file__).resolve().parent / "fake_fcc.py")
FAKE_CLAUDE = str(Path(__file__).resolve().parent / "fake_claude.py")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_dead(pids, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not any(procs.is_alive(p) for p in pids):
            return True
        time.sleep(0.1)
    return False


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def world(tmp_path, home, monkeypatch):
    """Config com o FCC numa porta livre, chave de teste e `fcc-server` falso.
    Devolve (config, settings, pids_path). No fim derruba o que ficou de pé."""
    port = free_port()
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    default = json.loads(Path(cfgmod.paths.project_root() / "config" / "backends.json").read_bytes())
    (cfg_dir / "backends.json").write_bytes(json.dumps(default).encode())
    (cfg_dir / "local.json").write_bytes(json.dumps({"backends": {
        "claude_code_fcc": {"base_url": f"http://127.0.0.1:{port}"},
        "fcc": {"base_url": f"http://127.0.0.1:{port}/v1"}}}).encode())
    monkeypatch.setenv("COCKPIT_CONFIG_DIR", str(cfg_dir))
    secrets = home / ".secrets"
    secrets.mkdir()
    (secrets / "nvidia.key").write_bytes(b"nvapi-chave-de-teste-0123456789")
    monkeypatch.setattr(fcc, "executable", lambda: [sys.executable, FAKE_FCC])
    pids = tmp_path / "fcc-pids.json"
    monkeypatch.setenv("FAKE_FCC_PIDS", str(pids))
    config = cfgmod.load_config()
    yield config, fcc.Settings.from_config(config), pids
    leftovers = []
    state = fcc.read_state()
    if state:
        leftovers.append(state["pid"])
        procs.kill_tree(state["pid"])
    if pids.exists():
        try:
            leftovers.append(json.loads(pids.read_bytes())["child"])
        except (ValueError, KeyError):
            pass
    for pid in leftovers:
        procs.kill_tree(pid)
    assert wait_dead(leftovers)


# ---------------------------------------------------------------- subir / estado / parar

def test_status_is_stopped_with_nothing_running(world):
    _, settings, _ = world
    current = fcc.status(settings)
    assert current["state"] == "parado" and current["healthy"] is False and current["own"] is False
    assert current["message"] == "FCC desligado"
    assert fcc.healthy(settings.base_url) is False


def test_start_status_stop_lifecycle_kills_the_whole_tree(world):
    _, settings, pids = world
    current = fcc.start(settings, timeout=30)
    assert current["state"] == "rodando" and current["own"] and current["healthy"]
    seen = json.loads(pids.read_bytes())
    parent, child = seen["parent"], seen["child"]
    assert procs.is_alive(parent) and procs.is_alive(child)
    # ambiente do servidor: só local, modelo escolhido, chave no ambiente, sem navegador
    env = seen["env"]
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == str(settings.port)
    assert env["MODEL"] == fcc.DEFAULT_MODEL and env["FCC_OPEN_BROWSER"] == "false"
    assert env["NVIDIA_NIM_API_KEY"] == "nvapi-chave-de-teste-0123456789"
    assert env["ANTHROPIC_BASE_URL"] is None
    # registro: PID do que o cockpit subiu, e a chave NÃO vai para ele
    state_text = fcc.state_path().read_bytes().decode()
    assert fcc.read_state()["pid"] == current["pid"] and "nvapi" not in state_text
    # o status de outro "processo" (mesmo registro) continua dizendo rodando
    assert fcc.status(settings)["state"] == "rodando"

    stopped, message = fcc.stop(settings, timeout=30)
    assert stopped and "encerrado" in message
    assert wait_dead([current["pid"], parent, child]), "sobrou processo do FCC"
    assert fcc.healthy(settings.base_url) is False
    assert fcc.read_state() is None and fcc.status(settings)["state"] == "parado"


def test_start_twice_does_not_spawn_another(world):
    _, settings, pids = world
    first = fcc.start(settings, timeout=30)
    before = json.loads(pids.read_bytes())
    again = fcc.start(settings, timeout=30)
    assert again["pid"] == first["pid"] and again["state"] == "rodando"
    assert json.loads(pids.read_bytes()) == before  # o falso reescreveria o arquivo se subisse outro
    assert fcc.stop(settings, timeout=30)[0]


def test_foreign_fcc_is_reported_used_and_never_stopped(world, tmp_path):
    _, settings, _ = world
    env = {**__import__("os").environ, "HOST": "127.0.0.1", "PORT": str(settings.port)}
    foreign = subprocess.Popen([sys.executable, FAKE_FCC], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not fcc.healthy(settings.base_url) and time.monotonic() < deadline:
            time.sleep(0.2)
        current = fcc.status(settings)
        assert current["state"] == "externo" and current["own"] is False and current["pid"] is None
        assert "outro programa" in current["message"]
        # start com FCC de fora no ar: usa, não sobe outro
        assert fcc.start(settings, timeout=5)["state"] == "externo"
        assert fcc.read_state() is None
        # stop: recusa, e o processo de fora continua vivo
        stopped, message = fcc.stop(settings, timeout=5)
        assert stopped is False and "não foi subido pelo cockpit" in message
        assert foreign.poll() is None and fcc.healthy(settings.base_url)
    finally:
        procs.kill_tree(foreign.pid)
        foreign.wait(timeout=15)


def test_start_refuses_a_busy_port_that_is_not_fcc(world):
    _, settings, pids = world
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", settings.port))
        sock.listen(8)
        with pytest.raises(fcc.FccError, match="ocupada por outro programa"):
            fcc.start(settings, timeout=5)
    assert not pids.exists() and fcc.read_state() is None


def test_start_without_key_or_executable_starts_nothing(world, home, monkeypatch):
    _, settings, pids = world
    (home / ".secrets" / "nvidia.key").unlink()
    with pytest.raises(fcc.FccError, match="sem chave"):
        fcc.start(settings, timeout=5)
    (home / ".secrets" / "nvidia.key").write_bytes(b"nvapi-chave-de-teste-0123456789")
    monkeypatch.setattr(fcc, "executable", lambda: None)
    with pytest.raises(fcc.FccError, match="fcc-server não encontrado"):
        fcc.start(settings, timeout=5)
    assert not pids.exists() and fcc.read_state() is None


def test_start_reports_a_server_that_dies_on_boot_without_the_key(world, monkeypatch):
    _, settings, _ = world
    monkeypatch.setenv("FAKE_FCC_EXIT", "3")
    with pytest.raises(fcc.FccError, match=r"terminou ao subir \(código 3\).*falha de subida simulada") as info:
        fcc.start(settings, timeout=30)
    assert "nvapi" not in str(info.value)
    assert fcc.read_state() is None


def test_stale_record_is_dropped_and_a_reused_pid_is_never_killed(world):
    _, settings, _ = world
    import os
    # registro de um PID que existe (este teste!) mas com outro instante de criação:
    # PID reaproveitado. Não pode virar "rodando" nem ser alvo de kill.
    fcc.write_state({"pid": os.getpid(), "created": 1, "port": settings.port,
                     "model": settings.model, "started_at": 0})
    assert fcc.own_pid() is None and fcc.read_state() is None
    assert procs.is_alive(os.getpid())
    stopped, message = fcc.stop(settings, timeout=5)
    assert stopped and message == "FCC já estava parado"
    fcc.write_state({"pid": 999999, "created": 5, "port": 1, "model": "x", "started_at": 0})
    assert fcc.own_pid() is None and fcc.read_state() is None


def test_cli_fcc_commands_and_exit_codes(world, capsys):
    assert main(["fcc", "status"]) == 0
    assert capsys.readouterr().out.startswith("parado: FCC desligado")
    assert main(["fcc", "stop"]) == 0
    assert "já estava parado" in capsys.readouterr().out
    assert main(["fcc", "start"]) == 0
    out = capsys.readouterr().out
    assert "subido pelo cockpit" in out
    assert main(["fcc", "status"]) == 0
    status_out = capsys.readouterr().out
    assert status_out.startswith("rodando:") and fcc.DEFAULT_MODEL in status_out
    assert main(["fcc", "stop"]) == 0
    assert "encerrado" in capsys.readouterr().out
    assert main(["fcc", "status"]) == 0
    assert capsys.readouterr().out.startswith("parado:")


def test_cli_stop_of_a_foreign_fcc_exits_1(world, capsys):
    _, settings, _ = world
    env = {**__import__("os").environ, "HOST": "127.0.0.1", "PORT": str(settings.port)}
    foreign = subprocess.Popen([sys.executable, FAKE_FCC], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not fcc.healthy(settings.base_url) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert main(["fcc", "status"]) == 0
        assert capsys.readouterr().out.startswith("externo:")
        assert main(["fcc", "stop"]) == 1
        assert foreign.poll() is None
    finally:
        procs.kill_tree(foreign.pid)
        foreign.wait(timeout=15)


# ---------------------------------------------------------------- claude_code_fcc

@pytest.fixture
def cc(world, tmp_path, monkeypatch):
    config, settings, _ = world
    log = tmp_path / "calls.jsonl"
    state = tmp_path / "fake-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    monkeypatch.setenv("FAKE_CLAUDE_PIDS", str(tmp_path / "claude-pids.json"))
    project = tmp_path / "projeto"
    project.mkdir()
    backend = cli_backends.make("claude_code_fcc", config["backends"]["claude_code_fcc"])
    monkeypatch.setattr(backend, "executable", lambda: [sys.executable, FAKE_CLAUDE])

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    yield backend, project, calls, settings
    procs.kill_all()
    assert procs.running() == []


def chat_of(project, **extra):
    chat = {"id": "c1", "project_dir": str(project), "mode": "read", "cli_session": {}}
    chat.update(extra)
    return chat


def test_config_has_both_new_backends_outside_the_order():
    config = cfgmod.load_config()
    assert "claude_code_fcc" not in config["order"] and "fcc" not in config["order"]
    assert config["backends"]["claude_code_fcc"]["kind"] == "cli"
    assert config["backends"]["claude_code_fcc"]["paid"] is False
    assert config["backends"]["fcc"]["kind"] == "http" and config["backends"]["fcc"]["paid"] is False
    assert isinstance(backends.make_backend("fcc", config["backends"]["fcc"]), backends.FccChatBackend)
    assert isinstance(cli_backends.make("claude_code_fcc", config["backends"]["claude_code_fcc"]),
                      cli_backends.ClaudeCodeFccBackend)


def test_available_is_gray_fast_when_fcc_is_down(cc):
    backend, _, _, _ = cc
    started = time.monotonic()
    assert backend.available() == (False, "FCC desligado")
    assert time.monotonic() - started < 2.5  # recusa de conexão local: imediato, nunca trava


def test_available_never_raises_when_the_health_probe_blows_up(cc, monkeypatch):
    backend, _, _, _ = cc
    monkeypatch.setattr(fcc, "_opener", None)  # qualquer exceção interna vira "desligado"
    assert backend.available() == (False, "FCC desligado")


def test_available_ok_with_fcc_up_and_the_two_cooldowns_are_independent(cc):
    backend, _, _, settings = cc
    fcc.start(settings, timeout=30)
    assert backend.available() == (True, "")
    assert backend.cooldown_id == "claude_fcc" and backend.session_key == "claude_fcc"
    sub = cli_backends.ClaudeCodeBackend("claude_code", {"model": "sonnet"})
    assert sub.cooldown_id == "claude"
    backends.layer.set_cooldown("claude", 300)  # assinatura pausada...
    assert backend.available() == (True, "")    # ...a rota grátis segue de pé
    backends.layer.set_cooldown("claude_fcc", 300)
    ok, reason = backend.available()
    assert ok is False and reason.startswith("em pausa até")
    assert sub.available()[0] is False           # a pausa da assinatura continua só dela
    assert fcc.stop(settings, timeout=30)[0]


def test_fcc_down_beats_a_pause_in_the_reason(cc):
    backend, _, _, _ = cc
    backends.layer.set_cooldown("claude_fcc", 300)
    assert backend.available() == (False, "FCC desligado")


def test_command_has_no_model_flag_and_env_points_at_fcc(cc, monkeypatch):
    backend, project, calls, settings = cc
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-teste-0123456789")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://nao.deve.chegar")
    fcc.start(settings, timeout=30)
    events = list(backend.send(chat_of(project), "oi"))
    call = calls()[0]
    assert "--model" not in call["argv"]
    assert "--strict-mcp-config" in call["argv"] and call["cwd"] == str(project)
    assert call["base_url"] == settings.base_url and call["auth_token"] == fcc.LOCAL_TOKEN
    assert call["has_api_key"] is False
    done = events[-1]
    assert done["type"] == "done" and done["backend"] == "claude_code_fcc"
    assert done["model"] == fcc.DEFAULT_MODEL            # o modelo por trás, não o rótulo claude-*
    assert set(done["cli_session"]) == {"claude_fcc"}    # sessão própria, não a da assinatura
    assert fcc.stop(settings, timeout=30)[0]


def test_session_is_resumed_and_kept_apart_from_the_subscription(cc):
    backend, project, calls, settings = cc
    fcc.start(settings, timeout=30)
    first = list(backend.send(chat_of(project), "um"))[-1]
    session = first["cli_session"]["claude_fcc"]
    chat = chat_of(project, cli_session={"claude": "sessao-da-assinatura", "claude_fcc": session})
    list(backend.send(chat, "dois"))
    argv = calls()[1]["argv"]
    assert argv[argv.index("--resume") + 1] == session   # retoma a do FCC, ignora a "claude"
    assert fcc.stop(settings, timeout=30)[0]


def test_send_with_fcc_down_is_unavailable_but_does_not_pause(cc):
    backend, project, calls, _ = cc
    with pytest.raises(Unavailable) as info:
        list(backend.send(chat_of(project), "oi"))
    assert str(info.value) == FCC_DOWN and backends.is_per_request(info.value, "claude_code_fcc")
    assert calls() == []  # nem chegou a subir o claude
    assert backends.layer.cooldown_until("claude_fcc") is None


def test_fcc_dying_mid_request_becomes_fcc_down_not_a_generic_error(cc, monkeypatch):
    backend, project, _, _ = cc
    states = iter([True, False])
    monkeypatch.setattr(fcc, "healthy", lambda *a, **k: next(states))

    def boom(self, chat, text, system=None):
        raise RuntimeError("claude_code_fcc: API Error: Unable to connect to API (ECONNREFUSED)")
        yield  # pragma: no cover
    monkeypatch.setattr(cli_backends.ClaudeCodeBackend, "send", boom)
    with pytest.raises(Unavailable) as info:
        list(backend.send(chat_of(project), "oi"))
    assert str(info.value) == FCC_DOWN


def test_a_real_error_with_fcc_alive_is_not_hidden(cc, monkeypatch):
    backend, project, _, _ = cc
    monkeypatch.setattr(fcc, "healthy", lambda *a, **k: True)

    def boom(self, chat, text, system=None):
        raise RuntimeError("claude_code_fcc: API Error: 402 billing")
        yield  # pragma: no cover
    monkeypatch.setattr(cli_backends.ClaudeCodeBackend, "send", boom)
    with pytest.raises(RuntimeError, match="402 billing"):
        list(backend.send(chat_of(project), "oi"))


def test_chain_skips_the_gray_backend_without_pausing_anything(cc, world):
    config, _, _ = world
    backend, project, _, _ = cc
    cid = chats.new_chat("claude_code_fcc", backend.model, project_dir=str(project))["id"]
    events = list(chain.run(cid, "oi", config=config, backends={"claude_code_fcc": backend}))
    assert events[-1]["type"] == "error" and "claude_code_fcc (FCC desligado)" in events[-1]["message"]
    assert backends.layer.cooldown_until("claude_fcc") is None


def test_chain_end_to_end_through_the_fake_fcc(cc, world):
    config, settings, _ = world
    backend, project, _, _ = cc
    fcc.start(settings, timeout=30)
    cid = chats.new_chat("claude_code_fcc", backend.model, project_dir=str(project))["id"]
    table = {"claude_code_fcc": backend}
    first = list(chain.run(cid, "um", config=config, backends=table))[-1]
    second = list(chain.run(cid, "dois", config=config, backends=table))[-1]
    assert first["type"] == "done" and second["text"].startswith("turno 2")
    assert set(chats.load(cid)["cli_session"]) == {"claude_fcc"}
    assert fcc.stop(settings, timeout=30)[0]


def test_chat_accepts_the_new_session_key():
    cid = chats.new_chat("claude_code_fcc", "m")["id"]
    chats.set_fields(cid, cli_session={"claude": "a", "claude_fcc": "b", "codex": "c"})
    assert chats.load(cid)["cli_session"]["claude_fcc"] == "b"
    with pytest.raises(ValueError, match="chave desconhecida"):
        chats.set_fields(cid, cli_session={"outra": "x"})


# ---------------------------------------------------------------- chat simples `fcc`

@pytest.fixture
def fcc_chat(world):
    config, settings, _ = world
    return backends.make_backend("fcc", config["backends"]["fcc"]), settings


def test_fcc_chat_available_follows_the_proxy(fcc_chat):
    backend, settings = fcc_chat
    assert backend.available() == (False, "FCC desligado")
    fcc.start(settings, timeout=30)
    assert backend.available() == (True, "")
    assert backend.key_status()["configured"] is True
    assert fcc.stop(settings, timeout=30)[0]


def test_fcc_chat_sends_through_chat_completions_without_a_real_key(fcc_chat):
    backend, settings = fcc_chat
    fcc.start(settings, timeout=30)
    events = list(backend.send({"messages": []}, "Reply with the single word PONG"))
    done = events[-1]
    assert [e["type"] for e in events] == ["delta", "done"]
    assert done["text"] == "PONG" and done["backend"] == "fcc"
    assert done["model"] == fcc.DEFAULT_MODEL
    assert done["usage"] == {"input_tokens": 5, "output_tokens": 2}
    assert backend.probe() == (False, "FAIL resposta inesperada (4 caracteres)")  # o falso responde PONG
    assert fcc.stop(settings, timeout=30)[0]


def test_fcc_chat_with_proxy_down_is_unavailable_and_per_request(fcc_chat):
    backend, _ = fcc_chat
    with pytest.raises(Unavailable) as info:
        list(backend.send({"messages": []}, "oi"))
    assert str(info.value) == FCC_DOWN and backends.is_per_request(info.value, "fcc")
    assert backend.probe() == (False, "SKIP FCC desligado")


def test_fcc_chat_connection_lost_mid_request_maps_to_fcc_down(fcc_chat, monkeypatch):
    backend, _ = fcc_chat
    states = iter([True, False])
    monkeypatch.setattr(fcc, "healthy", lambda *a, **k: next(states))

    def lost(*a, **k):
        raise Unavailable("chat_network")
    monkeypatch.setattr(backends.layer, "chat_route", lost)
    with pytest.raises(Unavailable) as info:
        list(backend.send({"messages": []}, "oi"))
    assert str(info.value) == FCC_DOWN


def test_fcc_chat_passes_a_generous_timeout(fcc_chat):
    backend, _ = fcc_chat
    history, kwargs = backend.request({"messages": []}, "oi")
    assert kwargs["timeout"] == 600 and kwargs["key"] == fcc.LOCAL_TOKEN
    assert kwargs["base_url"].endswith("/v1") and history[-1]["content"] == "oi"


# ---------------------------------------------------------------- doctor

def test_doctor_shows_both_backends_gray_when_down(world):
    config, _, _ = world
    started = time.monotonic()
    status = doctor.status(config)
    assert time.monotonic() - started < 5
    for bid in ("claude_code_fcc", "fcc"):
        assert status[bid]["available"] == [False, "FCC desligado"] and status[bid]["paid"] is False
    assert doctor.probe("fcc", config) == (False, "SKIP FCC desligado")
    assert doctor.probe("claude_code_fcc", config) == (False, "SKIP FCC desligado")


def test_doctor_probe_cli_passes_through_the_fake_fcc(cc, world):
    config, settings, _ = world
    backend, _, _, _ = cc
    fcc.start(settings, timeout=30)
    ok, message = backend.probe()
    assert (ok, message) == (False, "FAIL resposta inesperada")  # o claude falso nunca responde só "OK"
    assert fcc.stop(settings, timeout=30)[0]
