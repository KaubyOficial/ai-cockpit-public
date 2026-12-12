"""Story 4.1 — ai-memory: subir/parar/estado do servidor e o instalador idempotente.

Tudo com o `ai-memory serve` falso (`fake_ai_memory.py`) numa porta livre sorteada e com
pastas temporárias: nenhum teste aqui toca o servidor, o `config.toml` ou as chaves do dono.
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import __main__ as cli
from cockpit import memory_server as mem
from cockpit import procs

FAKE = str(Path(__file__).resolve().parent / "fake_ai_memory.py")
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "instalar-ai-memory.ps1"
GROQ_KEY = "gsk_chave-de-teste-groq-0123456789"
GEMINI_KEY = "AIza-chave-de-teste-gemini-0123456789"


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


def wait_healthy(base_url, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if mem.healthy(base_url):
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def world(tmp_path, home, monkeypatch):
    """Settings numa porta livre, chaves de teste e `ai-memory` falso. Devolve (settings,
    pids_path). No fim derruba o que ficou de pé."""
    port = free_port()
    settings = mem.Settings({"base_url": f"http://127.0.0.1:{port}"})
    secrets = home / ".secrets"
    secrets.mkdir()
    (secrets / "groq.key").write_bytes(GROQ_KEY.encode())
    (secrets / "gemini.key").write_bytes(GEMINI_KEY.encode())
    monkeypatch.setenv("LLM_API_KEY", "valor-herdado-que-deve-perder")
    monkeypatch.setattr(mem, "executable", lambda settings=None: [sys.executable, FAKE])
    pids = tmp_path / "memory-pids.json"
    monkeypatch.setenv("FAKE_AI_MEMORY_PIDS", str(pids))
    yield settings, pids
    leftovers = []
    state = mem.read_state()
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


# ---------------------------------------------------------------- configuração

def test_settings_defaults_and_config_block(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Dados\Local")
    default = mem.Settings.from_config({})
    assert default.base_url == "http://127.0.0.1:49374"
    assert (default.host, default.port) == ("127.0.0.1", 49374)
    assert default.exe == r"C:\Dados\Local\Programs\ai-memory\ai-memory.exe"
    custom = mem.Settings.from_config({"memory": {"base_url": "http://127.0.0.1:50000/",
                                                  "exe": "%LOCALAPPDATA%\\x\\am.exe"}})
    assert custom.base_url == "http://127.0.0.1:50000" and custom.port == 50000
    assert custom.exe == r"C:\Dados\Local\x\am.exe"
    assert mem.Settings.from_config(None).port == 49374


def test_token_reads_the_default_token_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert mem.token() is None
    folder = tmp_path / "local" / "ai-memory" / "auth-tokens"
    folder.mkdir(parents=True)
    (folder / "default").write_bytes(b"\xef\xbb\xbftok-123\r\n")
    assert mem.token() == "tok-123"
    (folder / "default").write_bytes(b"  \n")
    assert mem.token() is None


# ---------------------------------------------------------------- saúde / estado

def test_healthy_is_false_when_nothing_listens():
    assert mem.healthy(f"http://127.0.0.1:{free_port()}") is False


def test_status_is_down_with_nothing_running(world):
    settings, _ = world
    current = mem.status(settings)
    assert current["state"] == "desligado" and current["healthy"] is False and current["own"] is False
    assert current["detail"] == "memória desligada"


def test_status_down_says_when_not_installed(world, monkeypatch):
    settings, _ = world
    monkeypatch.setattr(mem, "executable", lambda settings=None: None)
    assert "não instalado" in mem.status(settings)["detail"]


def test_status_flags_a_port_taken_by_another_program(world):
    settings, _ = world
    with socket.socket() as sock:  # aceita a conexão e a fecha: não fala `/healthz`
        sock.bind(("127.0.0.1", settings.port))
        sock.listen(5)
        stop_accepting = threading.Event()

        def accept_and_close():
            sock.settimeout(0.2)
            while not stop_accepting.is_set():
                try:
                    sock.accept()[0].close()
                except OSError:
                    pass

        thread = threading.Thread(target=accept_and_close, daemon=True)
        thread.start()
        try:
            current = mem.status(settings)
            assert current["state"] == "erro" and "ocupada por outro programa" in current["detail"]
            assert mem.main("status", {"memory": {"base_url": settings.base_url}}) == 1
            with pytest.raises(mem.MemoryServerError, match="ocupada por outro programa"):
                mem.start(settings, timeout=2)
        finally:
            stop_accepting.set()
            thread.join(timeout=5)
    assert mem.read_state() is None


# ---------------------------------------------------------------- subir / parar

def test_start_status_stop_lifecycle_kills_the_whole_tree(world):
    settings, pids = world
    current = mem.start(settings, timeout=30)
    assert current["state"] == "ok" and current["own"] and current["healthy"]
    seen = json.loads(pids.read_bytes())
    parent, child = seen["parent"], seen["child"]
    assert procs.is_alive(parent) and procs.is_alive(child)
    assert seen["argv"] == ["serve", "--transport", "http", "--enable-api"]
    env = seen["env"]
    assert env["AI_MEMORY_BIND"] == f"127.0.0.1:{settings.port}"
    # o ARQUIVO vence a variável herdada; o Gemini vai para o fallback
    assert env["LLM_API_KEY"] == GROQ_KEY and env["GEMINI_API_KEY"] == GEMINI_KEY
    # o registro guarda PID e instante de criação, nunca a chave
    state_text = mem.state_path().read_bytes().decode()
    assert mem.read_state()["pid"] == current["pid"] and GROQ_KEY not in state_text
    assert GEMINI_KEY not in state_text
    assert mem.status(settings)["state"] == "ok"

    stopped, message = mem.stop(settings, timeout=30)
    assert stopped and "encerrado" in message
    assert wait_dead([current["pid"], parent, child]), "sobrou processo do ai-memory"
    assert mem.healthy(settings.base_url) is False
    assert mem.read_state() is None and mem.status(settings)["state"] == "desligado"


def test_start_twice_does_not_spawn_another(world):
    settings, pids = world
    first = mem.start(settings, timeout=30)
    parent = json.loads(pids.read_bytes())["parent"]
    second = mem.start(settings, timeout=30)
    assert second["pid"] == first["pid"] and json.loads(pids.read_bytes())["parent"] == parent


def test_stop_without_anything_running_is_a_noop(world):
    settings, _ = world
    assert mem.stop(settings) == (True, "ai-memory já estava parado")


def test_external_server_is_reported_and_never_touched(world):
    settings, _ = world
    foreign = subprocess.Popen([sys.executable, FAKE], env={**os.environ,
                               "AI_MEMORY_BIND": f"127.0.0.1:{settings.port}"})
    try:
        assert wait_healthy(settings.base_url)
        current = mem.status(settings)
        assert current["state"] == "externo" and current["own"] is False
        assert "não foi o cockpit" in current["detail"]
        assert mem.start(settings, timeout=5)["state"] == "externo"   # não sobe outro
        stopped, message = mem.stop(settings)
        assert stopped is False and "não foi subido pelo cockpit" in message
        assert foreign.poll() is None and mem.healthy(settings.base_url)
        assert mem.read_state() is None
    finally:
        procs.kill_tree(foreign.pid)
        foreign.wait(timeout=15)


def test_start_refuses_without_the_summary_key(world, home):
    settings, pids = world
    (home / ".secrets" / "groq.key").unlink()
    with pytest.raises(mem.MemoryServerError, match="groq.key"):
        mem.start(settings, timeout=5)
    assert mem.read_state() is None and not pids.exists()


def test_start_without_gemini_key_still_starts(world, home):
    settings, pids = world
    (home / ".secrets" / "gemini.key").unlink()
    mem.start(settings, timeout=30)
    env = json.loads(pids.read_bytes())["env"]
    assert env["LLM_API_KEY"] == GROQ_KEY and env["GEMINI_API_KEY"] is None


def test_start_refuses_when_not_installed(world, monkeypatch):
    settings, pids = world
    monkeypatch.setattr(mem, "executable", lambda settings=None: None)
    with pytest.raises(mem.MemoryServerError, match="não encontrado"):
        mem.start(settings, timeout=5)
    assert mem.read_state() is None and not pids.exists()


def test_start_refuses_a_host_outside_loopback(world):
    _, pids = world
    outside = mem.Settings({"base_url": "http://0.0.0.0:49999"})
    with pytest.raises(mem.MemoryServerError, match="só sobe em 127.0.0.1"):
        mem.start(outside, timeout=5)
    assert not pids.exists()


def test_start_reports_a_server_that_exits_and_clears_the_state(world, monkeypatch):
    settings, _ = world
    monkeypatch.setenv("FAKE_AI_MEMORY_EXIT", "3")
    with pytest.raises(mem.MemoryServerError, match="código 3.*falha de subida simulada"):
        mem.start(settings, timeout=30)
    assert mem.read_state() is None


def test_start_kills_what_it_started_when_it_never_answers(world, monkeypatch):
    settings, pids = world
    monkeypatch.setattr(mem, "healthy", lambda *a, **k: False)
    with pytest.raises(mem.MemoryServerError, match="não respondeu em 1s"):
        mem.start(settings, timeout=1)
    assert mem.read_state() is None
    assert wait_dead([json.loads(pids.read_bytes())["parent"]])


def test_stale_state_is_dropped(world):
    settings, _ = world
    mem.write_state({"pid": 2 ** 22 + 7, "created": 1})
    assert mem.own_pid() is None and mem.read_state() is None
    # PID vivo mas com outro instante de criação (PID reaproveitado) também cai
    mem.write_state({"pid": os.getpid(), "created": 1})
    assert mem.own_pid() is None and mem.read_state() is None
    assert mem.status(settings)["state"] == "desligado"


# ---------------------------------------------------------------- linha de comando

def test_main_start_status_stop_print_and_exit_codes(world, capsys, monkeypatch):
    settings, _ = world
    config = {"memory": {"base_url": settings.base_url}}
    assert mem.main("status", config) == 0
    assert capsys.readouterr().out.startswith("desligado: memória desligada")
    assert mem.main("start", config) == 0
    assert capsys.readouterr().out.startswith("ok: ai-memory no ar em ")
    assert mem.main("status", config) == 0
    assert capsys.readouterr().out.startswith("ok:")
    assert mem.main("stop", config) == 0
    assert "encerrado" in capsys.readouterr().out
    assert mem.main("status", config) == 0
    assert capsys.readouterr().out.startswith("desligado:")


def test_main_reports_errors_on_stderr_with_exit_1(world, capsys, home):
    settings, _ = world
    (home / ".secrets" / "groq.key").unlink()
    assert mem.main("start", {"memory": {"base_url": settings.base_url}}) == 1
    assert "erro: sem chave do resumidor" in capsys.readouterr().err


def test_python_dash_m_cockpit_memory_subcommand(world, capsys, monkeypatch):
    settings, _ = world
    monkeypatch.setattr(cli, "load_config", lambda: {"memory": {"base_url": settings.base_url}})
    assert cli.main(["memory", "status"]) == 0
    assert capsys.readouterr().out.startswith("desligado:")
    assert cli.main(["memory", "start"]) == 0
    assert cli.main(["memory", "status"]) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("ok:")
    assert cli.main(["memory", "stop"]) == 0


# ---------------------------------------------------------------- instalador (PowerShell)

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
needs_powershell = pytest.mark.skipif(not POWERSHELL, reason="PowerShell não encontrado")

OLD_CONFIG = (
    '# ai-memory configuration.\n'
    'language = "en"\n'
    '\n'
    'llm_provider = "gemini"\n'
    'llm_model = "gemini-2.5-flash"\n'
    '\n'
    'bind = "127.0.0.1:{port}"\n'
    '\n'
    '# [[llm_fallbacks]]\n'
    '#   provider    = "openai-compat"\n'
    '\n'
    '[web]\n'
    'enabled = false\n'
)


@pytest.fixture
def installer_world(tmp_path):
    data = tmp_path / "am-data"
    (data / "auth-tokens").mkdir(parents=True)
    (data / "auth-tokens" / "default").write_bytes(b"token-de-teste")
    (data / "config.toml").write_bytes(OLD_CONFIG.format(port=free_port()).encode("utf-8"))
    exe = tmp_path / "ai-memory.cmd"
    exe.write_bytes(b"@echo off\r\necho ai-memory 0.0-fake\r\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "groq.key").write_bytes(GROQ_KEY.encode())
    (secrets / "gemini.key").write_bytes(GEMINI_KEY.encode())
    return data, exe, secrets


def run_installer(data, exe, secrets):
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
         "-DataDir", str(data), "-ExePath", str(exe), "-SecretsDir", str(secrets), "-NoInstall"],
        capture_output=True, timeout=180)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def backups(data):
    return sorted(p.name for p in Path(data).glob("config.toml.bak-*"))


@needs_powershell
def test_installer_twice_changes_nothing_the_second_time(installer_world):
    data, exe, secrets = installer_world
    config = data / "config.toml"
    first = run_installer(data, exe, secrets)
    out1 = first.stdout.decode("utf-8", "replace")
    assert first.returncode == 0, out1 + first.stderr.decode("utf-8", "replace")
    assert "config.toml updated" in out1 and "done: updated config.toml" in out1
    text = config.read_bytes().decode("utf-8")
    assert not config.read_bytes().startswith(b"\xef\xbb\xbf")
    assert 'llm_provider = "openai-compat"' in text
    assert 'llm_model = "openai/gpt-oss-120b"' in text
    assert 'llm_base_url = "https://api.groq.com/openai/v1"' in text
    assert "gemini-2.5-flash" not in text and text.count('llm_provider') == 1
    assert text.count("\nconsolidate_on_session_end = true\n") == 1   # resumo por IA em todo fim de sessão
    assert text.count("\n[[llm_fallbacks]]\n") == 1
    assert 'api_key_env = "GEMINI_API_KEY"' in text and 'model       = "gemini-3.6-flash"' in text
    assert "[web]\nenabled = false" in text and 'language = "en"' in text   # o resto intacto
    assert len(backups(data)) == 1
    assert GROQ_KEY not in text and GEMINI_KEY not in text
    assert GROQ_KEY not in out1 and GEMINI_KEY not in out1

    before, bak_before = sha(config), backups(data)
    second = run_installer(data, exe, secrets)
    out2 = second.stdout.decode("utf-8", "replace")
    assert second.returncode == 0, out2
    assert "nothing to do" in out2
    assert sha(config) == before and backups(data) == bak_before     # nada novo, nem backup
    third = run_installer(data, exe, secrets)
    assert third.returncode == 0 and sha(config) == before and backups(data) == bak_before
    assert (data / "config.toml").read_bytes().decode("utf-8").count("[[llm_fallbacks]]") == 2  # 1 real + 1 comentado


@needs_powershell
def test_installer_leaves_a_ready_config_byte_identical(installer_world):
    data, exe, secrets = installer_world
    assert run_installer(data, exe, secrets).returncode == 0
    ready = sha(data / "config.toml")
    for path in backups(data):
        (data / path).unlink()
    result = run_installer(data, exe, secrets)
    assert result.returncode == 0 and sha(data / "config.toml") == ready and backups(data) == []


@needs_powershell
def test_installer_strips_a_bom_and_keeps_crlf(installer_world):
    data, exe, secrets = installer_world
    raw = OLD_CONFIG.format(port=free_port()).replace("\n", "\r\n").encode("utf-8")
    (data / "config.toml").write_bytes(b"\xef\xbb\xbf" + raw)
    result = run_installer(data, exe, secrets)
    assert result.returncode == 0, result.stdout.decode("utf-8", "replace")
    written = (data / "config.toml").read_bytes()
    assert not written.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in written.replace(b"\r\n", b"")    # nenhuma quebra solta: tudo CRLF
    assert b'llm_provider = "openai-compat"\r\n' in written
    assert b"consolidate_on_session_end = true\r\n" in written


@needs_powershell
def test_installer_turns_on_session_end_consolidation_over_an_explicit_false(installer_world):
    data, exe, secrets = installer_world
    old = (data / "config.toml").read_bytes().decode("utf-8")
    (data / "config.toml").write_bytes(
        old.replace('language = "en"\n', 'language = "en"\nconsolidate_on_session_end = false\n').encode("utf-8"))
    assert run_installer(data, exe, secrets).returncode == 0
    text = (data / "config.toml").read_bytes().decode("utf-8")
    assert text.count("consolidate_on_session_end") == 1
    assert "\nconsolidate_on_session_end = true\n" in text


@needs_powershell
def test_installer_fails_without_the_summary_key(installer_world):
    data, exe, secrets = installer_world
    (secrets / "groq.key").unlink()
    result = run_installer(data, exe, secrets)
    assert result.returncode == 1
    assert "ERROR" in result.stdout.decode("utf-8", "replace")


@needs_powershell
def test_installer_refuses_a_port_used_by_another_program(installer_world):
    data, exe, secrets = installer_world
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        (data / "config.toml").write_bytes(OLD_CONFIG.format(port=port).encode("utf-8"))
        result = run_installer(data, exe, secrets)
    assert result.returncode == 1
    assert "not ai-memory" in result.stdout.decode("utf-8", "replace")


@needs_powershell
def test_installer_accepts_a_port_where_ai_memory_answers(installer_world, monkeypatch):
    data, exe, secrets = installer_world
    port = free_port()
    (data / "config.toml").write_bytes(OLD_CONFIG.format(port=port).encode("utf-8"))
    server = subprocess.Popen([sys.executable, FAKE], env={**os.environ,
                              "AI_MEMORY_BIND": f"127.0.0.1:{port}"})
    try:
        assert wait_healthy(f"http://127.0.0.1:{port}")
        result = run_installer(data, exe, secrets)
        assert result.returncode == 0
        assert "answering /healthz" in result.stdout.decode("utf-8", "replace")
    finally:
        procs.kill_tree(server.pid)
        server.wait(timeout=15)
