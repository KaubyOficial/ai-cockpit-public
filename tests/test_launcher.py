"""Story 6.2 — atalho e launcher: `up`, `down`, `serve --services` e os scripts de atalho.

Tudo com o FCC e o ai-memory FALSOS (`serve_with_fakes.py`) em portas livres sorteadas e pastas
temporárias: nenhum teste toca o FCC, o ai-memory, as chaves ou os chats do dono. A morte do
servidor "à força" usa o mesmo `taskkill /PID <pid> /T /F`.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import __main__ as cli
from cockpit import dialogs, fcc, launcher, logsetup, procs, server
from cockpit import config as cfgmod
from cockpit import memory_server as mem

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FAKE_FCC = str(HERE / "fake_fcc.py")
WRAPPER = str(HERE / "serve_with_fakes.py")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Job Object e taskkill: Windows")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(check, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return False


def wait_dead(pids, seconds=20):
    return wait_for(lambda: not any(procs.is_alive(p) for p in pids), seconds)


def hard_kill(pid):
    """O que o stop.ps1 faz: taskkill /PID <pid> /T /F (a árvore do dono da porta)."""
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)


class World:
    def __init__(self, tmp_path, monkeypatch, home):
        self.port = free_port()
        self.fcc_port = free_port()
        self.mem_port = free_port()
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        default = json.loads((ROOT / "config" / "backends.json").read_bytes())
        (cfg_dir / "backends.json").write_bytes(json.dumps(default).encode())
        (cfg_dir / "local.json").write_bytes(json.dumps({
            "backends": {"claude_code_fcc": {"base_url": f"http://127.0.0.1:{self.fcc_port}"},
                         "fcc": {"base_url": f"http://127.0.0.1:{self.fcc_port}/v1"}},
            "memory": {"base_url": f"http://127.0.0.1:{self.mem_port}"}}).encode())
        monkeypatch.setenv("COCKPIT_CONFIG_DIR", str(cfg_dir))
        monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
        secrets = home / ".secrets"
        secrets.mkdir()
        (secrets / "nvidia.key").write_bytes(b"nvapi-chave-de-teste-0123456789")
        (secrets / "groq.key").write_bytes(b"gsk_chave-de-teste-groq-0123456789")
        self.fcc_pids = tmp_path / "fcc-pids.json"
        self.mem_pids = tmp_path / "mem-pids.json"
        monkeypatch.setenv("FAKE_FCC_PIDS", str(self.fcc_pids))
        monkeypatch.setenv("FAKE_AI_MEMORY_PIDS", str(self.mem_pids))
        monkeypatch.setattr(launcher, "server_argv", lambda port: [
            sys.executable, WRAPPER, "serve", "--port", str(port), "--services"])
        self.config = cfgmod.load_config()
        self.fcc_settings = fcc.Settings.from_config(self.config)
        self.mem_settings = mem.Settings.from_config(self.config)
        self.opened = []
        self.out = tmp_path / "out.txt"

    def up(self, **kwargs):
        with open(self.out, "w", encoding="utf-8") as out:
            kwargs.setdefault("timeout", 90)
            return launcher.up(self.config, self.port, opener=self.opened.append, out=out, **kwargs)

    def output(self):
        return self.out.read_text(encoding="utf-8")

    def pids(self):
        """Todos os PIDs que valem: servidor, FCC (pai+filho) e ai-memory (pai+filho) falsos."""
        found = {}
        server_state = launcher.read_server_state()
        if server_state:
            found["server"] = server_state["pid"]
        for name, path in (("fcc", self.fcc_pids), ("memory", self.mem_pids)):
            if path.exists():
                try:
                    data = json.loads(path.read_bytes())
                except ValueError:
                    continue
                found[name] = data["parent"]
                found[name + "-child"] = data["child"]
        return found

    def teardown(self):
        leftovers = list(self.pids().values())
        for pid in leftovers:
            procs.kill_tree(pid)
        for state_pid in (fcc.read_state() or {}).get("pid"), (mem.read_state() or {}).get("pid"):
            if state_pid:
                procs.kill_tree(state_pid)
                leftovers.append(state_pid)
        assert wait_dead(leftovers)


@pytest.fixture
def world(tmp_path, home, monkeypatch):
    w = World(tmp_path, monkeypatch, home)
    yield w
    w.teardown()


@pytest.fixture
def live_cockpit(tmp_path):
    """Um servidor do cockpit de verdade (sem serviços), em thread, numa porta livre."""
    logsetup.setup_logging()
    httpd = server.make_server(0, web_dir=ROOT / "web")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


# ---------------------------------------------------------------- o que a config liga

def _config(fcc_on=True, fcc_plain_on=True, memory_on=True):
    return {"backends": {"claude_code_fcc": {"enabled": fcc_on}, "fcc": {"enabled": fcc_plain_on}},
            "memory": {"enabled": memory_on}}


def test_wanted_services_follow_the_config():
    assert launcher.wanted_services(_config()) == ["fcc", "memory"]
    assert launcher.wanted_services(_config(fcc_on=False)) == ["fcc", "memory"]      # `fcc` basta
    assert launcher.wanted_services(_config(fcc_plain_on=False)) == ["fcc", "memory"]  # `claude_code_fcc` basta
    assert launcher.wanted_services(_config(False, False, True)) == ["memory"]
    assert launcher.wanted_services(_config(True, True, False)) == ["fcc"]
    assert launcher.wanted_services(_config(False, False, False)) == []
    assert launcher.wanted_services({}) == []


def test_real_config_wants_both_services():
    """A config entregue no git liga o FCC e a memória: é o que o ícone sobe."""
    assert launcher.wanted_services(cfgmod.load_config()) == ["fcc", "memory"]


# ---------------------------------------------------------------- a porta responde como cockpit?

def test_answers_tells_cockpit_other_and_nobody(live_cockpit):
    assert launcher.answers(live_cockpit) == "cockpit"
    assert launcher.answers(free_port()) is None
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen(1)
    try:
        # aceita e responde lixo: escuta, mas não é HTTP do cockpit
        def junk():
            conn, _ = other.accept()
            conn.recv(100)
            conn.sendall(b"HTTP/1.0 200 OK\r\nServer: Outro\r\n\r\n")
            conn.close()
        thread = threading.Thread(target=junk, daemon=True)
        thread.start()
        assert launcher.answers(other.getsockname()[1]) == "outro"
        thread.join(5)
    finally:
        other.close()


# ---------------------------------------------------------------- registro do servidor

def test_register_is_exclusive_and_stale_records_are_dropped(world):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        launcher.paths.ensure_dirs()
        launcher.server_state_path().write_bytes(json.dumps(
            {"pid": sleeper.pid, "created": procs.start_time(sleeper.pid), "port": 1}).encode())
        assert launcher.own_server_pid() == sleeper.pid
        with pytest.raises(launcher.LauncherError, match="já há um servidor"):
            launcher.register_server(world.port)
        launcher.unregister_server()          # não é deste processo: o registro do outro fica
        assert launcher.own_server_pid() == sleeper.pid
    finally:
        procs.kill_tree(sleeper.pid)
        sleeper.wait(10)
    assert launcher.own_server_pid() is None  # processo morto: registro velho descartado
    assert not launcher.server_state_path().exists()
    launcher.register_server(world.port)      # e agora este processo pode registrar
    assert launcher.read_server_state()["pid"] == os.getpid()
    launcher.unregister_server()
    assert not launcher.server_state_path().exists()


def test_pid_reuse_with_other_creation_time_is_not_ours(world):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        launcher.paths.ensure_dirs()
        launcher.server_state_path().write_bytes(json.dumps(
            {"pid": sleeper.pid, "created": 1, "port": 1}).encode())
        assert launcher.own_server_pid() is None   # PID existe, mas não é o processo registrado
        assert procs.is_alive(sleeper.pid)
    finally:
        procs.kill_tree(sleeper.pid)
        sleeper.wait(10)


# ---------------------------------------------------------------- Job Object

@windows_only
def test_service_job_kills_adopted_process_only(world):
    job = procs.ServiceJob()
    assert job.active
    inside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert job.adopt(inside) is True
        job.close()
        assert wait_dead([inside.pid])
        assert procs.is_alive(outside.pid)     # quem não entrou no job nunca é tocado
        job.close()                            # idempotente
        assert job.adopt(outside) is False     # job fechado não adota
    finally:
        procs.kill_tree(outside.pid)
        procs.kill_tree(inside.pid)


@windows_only
def test_service_job_adopt_tree_takes_the_children_that_already_exist(world):
    """Serviço subido antes (launcher + filho Python, como o `fcc-server`): o job leva os dois."""
    job = procs.ServiceJob()
    parent = subprocess.Popen([sys.executable, "-c", (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)")])
    try:
        assert wait_for(lambda: len(procs.descendants(parent.pid)) == 1)
        child = procs.descendants(parent.pid)[0]
        assert job.adopt_tree(parent.pid) is True
        job.close()
        assert wait_dead([parent.pid, child])
    finally:
        job.close()
        procs.kill_tree(parent.pid)


# ---------------------------------------------------------------- up

def test_up_when_already_running_only_opens_the_browser(world, live_cockpit, monkeypatch):
    monkeypatch.setattr(launcher, "spawn_server",
                        lambda port: pytest.fail("não pode subir uma segunda cópia"))
    world.port = live_cockpit
    assert world.up() == 0
    assert world.opened == [f"http://127.0.0.1:{live_cockpit}"]
    assert "já está no ar" in world.output()


def test_up_no_browser_does_not_open(world, live_cockpit):
    world.port = live_cockpit
    assert world.up(open_browser=False) == 0
    assert world.opened == []


def test_up_refuses_a_port_held_by_another_program(world, capsys):
    other = socket.socket()
    other.bind(("127.0.0.1", 0))
    other.listen(5)
    stop = threading.Event()

    def answer():
        other.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = other.accept()
            except OSError:
                continue
            conn.recv(100)
            conn.sendall(b"HTTP/1.0 200 OK\r\nServer: Outro\r\nContent-Length: 0\r\n\r\n")
            conn.close()

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    try:
        world.port = other.getsockname()[1]
        assert world.up() == 1
        assert "ocupada por outro programa" in capsys.readouterr().err
        assert world.opened == []
    finally:
        stop.set()
        thread.join(5)
        other.close()


def test_up_hidden_failure_shows_a_window_and_exit_3(world, monkeypatch):
    boxes = []
    monkeypatch.setattr(dialogs, "message_box", lambda title, text, kind="error": boxes.append((title, text, kind)))
    monkeypatch.setattr(launcher, "server_argv", lambda port: [sys.executable, "-c", "import sys; sys.exit(7)"])
    assert world.up(hidden=True) == launcher.EXIT_SHOWN == 3
    assert len(boxes) == 1 and boxes[0][2] == "error"
    assert "não abriu" in boxes[0][1] and "código 7" in boxes[0][1]
    assert world.opened == []


@windows_only
def test_up_cold_then_again_then_hard_kill_leaves_nothing(world):
    """(a) abrir do zero; (b) abrir de novo não duplica; (c) matar o servidor à força leva o FCC
    e o ai-memory do cockpit junto, e libera as três portas."""
    assert world.up() == 0
    assert world.opened == [f"http://127.0.0.1:{world.port}"]
    pids = world.pids()
    assert set(pids) == {"server", "fcc", "fcc-child", "memory", "memory-child"}
    assert fcc.healthy(world.fcc_settings.base_url) and mem.healthy(world.mem_settings.base_url)
    assert fcc.status(world.fcc_settings)["own"] and mem.status(world.mem_settings)["own"]
    assert launcher.read_services()["services"]["fcc"]["ok"] is True
    # o FCC e o ai-memory são filhos do servidor (é o que o taskkill /T enxerga)
    assert all(procs.is_alive(p) for p in pids.values())

    assert world.up() == 0                       # (b) de novo
    assert world.pids() == pids                  # o mesmo servidor, nenhum processo novo
    assert world.opened == [f"http://127.0.0.1:{world.port}"] * 2
    assert "já está no ar" in world.output()

    hard_kill(pids["server"])                    # (c) "Parar tudo"
    assert wait_dead(list(pids.values())), {k: procs.is_alive(v) for k, v in pids.items()}
    assert wait_for(lambda: launcher.answers(world.port) is None)
    assert wait_for(lambda: not fcc.healthy(world.fcc_settings.base_url)
                    and not mem.healthy(world.mem_settings.base_url))


@windows_only
def test_job_object_covers_services_even_when_the_process_tree_is_gone(world):
    """Mesmo que a árvore de PIDs não ligue o serviço ao servidor, o job o leva junto."""
    assert world.up() == 0
    pids = world.pids()
    # mata SÓ o processo do servidor (sem /T): o Windows fecha o job e mata os membros
    subprocess.run(["taskkill", "/PID", str(pids["server"]), "/F"], capture_output=True, timeout=30)
    assert wait_dead(list(pids.values())), {k: procs.is_alive(v) for k, v in pids.items()}


@windows_only
def test_down_stops_server_and_own_services_and_cleans_state(world):
    assert world.up() == 0
    pids = world.pids()
    out = world.out.parent / "down.txt"
    with open(out, "w", encoding="utf-8") as handle:
        assert launcher.down(world.config, world.port, out=handle) == 0
    assert wait_dead(list(pids.values()))
    assert launcher.answers(world.port) is None
    assert launcher.read_server_state() is None
    assert fcc.read_state() is None and mem.read_state() is None
    text = out.read_text(encoding="utf-8")
    assert "servidor encerrado" in text
    assert text.count("encerrado junto com o servidor") == 2   # FCC e ai-memory do cockpit
    with open(out, "w", encoding="utf-8") as handle:       # parar de novo: nada a fazer, sem erro
        assert launcher.down(world.config, world.port, out=handle) == 0
    assert "já estava parado" in out.read_text(encoding="utf-8")


@windows_only
def test_external_fcc_and_memory_survive_hard_kill_and_down(world, monkeypatch):
    """(e) um FCC e um ai-memory que NÃO foram subidos pelo cockpit nunca são tocados."""
    env_fcc = {"HOST": "127.0.0.1", "PORT": str(world.fcc_port)}
    env_mem = {"AI_MEMORY_BIND": f"127.0.0.1:{world.mem_port}"}
    external_fcc = subprocess.Popen([sys.executable, FAKE_FCC], env={**os.environ, **env_fcc,
                                                                     "FAKE_FCC_PIDS": str(world.fcc_pids)})
    outside = []
    external_mem = subprocess.Popen([sys.executable, str(HERE / "fake_ai_memory.py")],
                                    env={**os.environ, **env_mem, "FAKE_AI_MEMORY_PIDS": str(world.mem_pids)})
    try:
        assert wait_for(lambda: fcc.healthy(world.fcc_settings.base_url)
                        and mem.healthy(world.mem_settings.base_url))
        outside.extend(world.pids().values())          # pai e filho dos dois externos
        assert fcc.status(world.fcc_settings)["state"] == "externo"
        assert mem.status(world.mem_settings)["state"] == "externo"

        assert world.up() == 0
        server_pid = world.pids()["server"]
        assert "já no ar por fora, não é tocado" in world.output()
        assert fcc.read_state() is None and mem.read_state() is None   # o cockpit não registrou nada

        hard_kill(server_pid)
        assert wait_dead([server_pid])
        assert all(procs.is_alive(p) for p in outside)
        assert fcc.healthy(world.fcc_settings.base_url) and mem.healthy(world.mem_settings.base_url)

        # `down` sem servidor registrado: também os deixa em paz e diz isso
        out = world.out.parent / "down-ext.txt"
        with open(out, "w", encoding="utf-8") as handle:
            assert launcher.down(world.config, world.port, out=handle) == 0
        text = out.read_text(encoding="utf-8")
        assert text.count("de fora, mantido no ar") == 2
        assert all(procs.is_alive(p) for p in outside)
    finally:
        for process in (external_fcc, external_mem):
            procs.kill_tree(process.pid)
        for pid in outside:
            procs.kill_tree(pid)


@windows_only
def test_fcc_started_earlier_by_the_cockpit_is_adopted_and_dies_with_the_server(world, monkeypatch):
    """Um FCC subido antes pelo cockpit (`fcc start`) também sai junto com o servidor."""
    monkeypatch.setattr(fcc, "executable", lambda: [sys.executable, FAKE_FCC])
    fcc.start(world.fcc_settings, timeout=30)
    earlier = world.pids()
    assert fcc.status(world.fcc_settings)["own"]
    assert world.up() == 0
    server_pid = world.pids()["server"]
    hard_kill(server_pid)                     # o FCC NÃO é filho do servidor: só o job o alcança
    assert wait_dead([server_pid, earlier["fcc"], earlier["fcc-child"]])


@windows_only
def test_missing_service_does_not_block_the_cockpit(world, home):
    """Sem a chave do FCC o cockpit abre do mesmo jeito; a falta fica dita (log, stdout e aviso)."""
    (home / ".secrets" / "nvidia.key").unlink()
    boxes = []
    import cockpit.dialogs as dlg
    original = dlg.message_box
    dlg.message_box = lambda title, text, kind="error": boxes.append((text, kind))
    try:
        assert world.up(hidden=True) == 0
    finally:
        dlg.message_box = original
    assert world.opened == [f"http://127.0.0.1:{world.port}"]
    assert mem.healthy(world.mem_settings.base_url) and not fcc.healthy(world.fcc_settings.base_url)
    assert len(boxes) == 1 and boxes[0][1] == "warning" and "sem chave" in boxes[0][0]
    assert "sem chave" in world.output()


@windows_only
def test_down_refuses_a_server_it_did_not_start(world, live_cockpit):
    world.port = live_cockpit
    out = world.out.parent / "down-un.txt"
    with open(out, "w", encoding="utf-8") as handle:
        assert launcher.down(world.config, live_cockpit, out=handle) == 1
    assert "não foi subido por este programa" in out.read_text(encoding="utf-8")
    assert launcher.answers(live_cockpit) == "cockpit"      # e continua de pé


def test_serve_without_services_still_registers_and_cleans_up(world):
    """`serve` puro (sem --services) também se registra, para o `down` achá-lo, e desfaz ao sair."""
    process = subprocess.Popen([sys.executable, WRAPPER, "serve", "--port", str(world.port)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_for(lambda: launcher.answers(world.port) == "cockpit")
        assert launcher.read_server_state()["pid"] == process.pid
        assert launcher.read_services() is None            # sem --services não há o que reportar
        assert not fcc.healthy(world.fcc_settings.base_url)  # e nada de FCC subiu
    finally:
        procs.kill_tree(process.pid)
        process.wait(15)


def test_second_server_on_the_same_port_is_refused_and_keeps_the_first_record(world):
    first = subprocess.Popen([sys.executable, WRAPPER, "serve", "--port", str(world.port)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_for(lambda: launcher.answers(world.port) == "cockpit")
        second = subprocess.run([sys.executable, WRAPPER, "serve", "--port", str(world.port), "--services"],
                                capture_output=True, timeout=60)
        assert second.returncode == 1 and b"ocupada" in second.stderr
        assert launcher.read_server_state()["pid"] == first.pid   # o registro do 1º continua
        assert not fcc.healthy(world.fcc_settings.base_url)       # o 2º não subiu serviço nenhum
    finally:
        procs.kill_tree(first.pid)
        first.wait(15)


# ---------------------------------------------------------------- linha de comando

def test_cli_has_up_and_down_with_documented_flags():
    parser = cli.build_parser()
    args = parser.parse_args(["up", "--no-browser", "--hidden", "--port", "6000"])
    assert (args.command, args.no_browser, args.hidden, args.port) == ("up", True, True, 6000)
    args = parser.parse_args(["down"])
    assert (args.command, args.hidden, args.port) == ("down", False, server.DEFAULT_PORT)
    assert parser.parse_args(["serve", "--services"]).services is True
    assert parser.parse_args(["serve"]).services is False


def test_hidden_up_with_broken_install_shows_a_window(monkeypatch):
    boxes = []
    monkeypatch.setattr(dialogs, "message_box", lambda title, text, kind="error": boxes.append(text))
    monkeypatch.setattr(cli, "_HEAVY_IMPORT_ERROR", RuntimeError("packages\\ai_fallback não encontrado"))
    assert cli.main(["up", "--hidden"]) == cli.EXIT_SHOWN
    assert boxes and "ai_fallback" in boxes[0]
    assert cli.main(["up"]) == cli.EXIT_ERROR          # sem --hidden: só stderr, sem janela
    assert len(boxes) == 1


# ---------------------------------------------------------------- arquivos de atalho

SCRIPT_FILES = ("abrir.cmd", "parar.cmd", "scripts/oculto.vbs", "scripts/criar-atalho.ps1",
                "scripts/ai-cockpit.ico", "web/favicon.svg")


def test_launcher_files_exist_and_text_ones_are_plain_ascii():
    for name in SCRIPT_FILES:
        assert (ROOT / name).is_file(), name
    for name in SCRIPT_FILES:
        if name.endswith(".ico"):
            continue
        data = (ROOT / name).read_bytes()
        assert max(data) < 128, f"{name}: byte fora do ASCII (PS 5.1 lê sem BOM como ANSI)"
        assert not [b for b in data if b < 32 and b not in (9, 10, 13)], f"{name}: caractere de controle"


def test_cmd_files_call_the_hidden_vbs_with_the_right_action():
    for name, action in (("abrir.cmd", "open"), ("parar.cmd", "down")):
        text = (ROOT / name).read_bytes().decode("ascii")
        assert text.startswith("@echo off")
        assert f'wscript.exe //nologo "%~dp0scripts\\oculto.vbs" {action}' in text
        assert "\r\n" in text and "\n" not in text.replace("\r\n", "")   # .cmd em CRLF
    vbs = (ROOT / "scripts" / "oculto.vbs").read_bytes().decode("ascii")
    assert 'cmd = "python -m cockpit " & action & " --hidden"' in vbs
    assert "shell.Run(cmd, 0, True)" in vbs
    # sem argumento = open: e o que o launch.ps1 dispara ao abrir o "url" da entrada ai-cockpit
    assert 'action = "open"' in vbs and 'action <> "open" And action <> "up" And action <> "down"' in vbs


def test_icon_is_a_valid_multisize_ico():
    data = (ROOT / "scripts" / "ai-cockpit.ico").read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00"
    assert int.from_bytes(data[4:6], "little") == 6
    svg = (ROOT / "web" / "favicon.svg").read_text(encoding="ascii")
    assert "#7c3aed" in svg and "#db2777" in svg and "rx=\"7\"" in svg
    assert 'href="favicon.svg"' in (ROOT / "web" / "index.html").read_text(encoding="utf-8")


def test_server_serves_the_favicon(live_cockpit):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", live_cockpit, timeout=10)
    conn.request("GET", "/favicon.svg")
    response = conn.getresponse()
    body = response.read()
    conn.close()
    assert response.status == 200 and response.getheader("Content-Type") == "image/svg+xml"
    assert body.startswith(b"<!--") and b"<svg" in body


@windows_only
def test_criar_atalho_creates_and_removes_two_shortcuts_idempotently(tmp_path):
    desktop = tmp_path / "desk"
    desktop.mkdir()
    script = str(ROOT / "scripts" / "criar-atalho.ps1")

    def run(*extra):
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
                               "-DesktopPath", str(desktop), *extra],
                              capture_output=True, text=True, timeout=120)

    first = run()
    assert first.returncode == 0, first.stderr
    names = sorted(p.name for p in desktop.iterdir())
    assert names == ["AI Cockpit.lnk", "Parar AI Cockpit.lnk"]
    probe = ("$s = New-Object -ComObject WScript.Shell; foreach ($n in 'AI Cockpit','Parar AI Cockpit') "
             "{ $l = $s.CreateShortcut((Join-Path $env:T_DESK ($n + '.lnk'))); "
             "$l.TargetPath; $l.Arguments; $l.WorkingDirectory; $l.IconLocation }")
    shown = subprocess.run(["powershell", "-NoProfile", "-Command", probe], capture_output=True, text=True,
                           timeout=60, env={**os.environ, "T_DESK": str(desktop)}).stdout.splitlines()
    assert shown[0].lower().endswith("system32\\wscript.exe")
    assert shown[1] == f'"{ROOT / "scripts" / "oculto.vbs"}" open'
    assert shown[2] == str(ROOT)
    assert shown[3] == f'{ROOT / "scripts" / "ai-cockpit.ico"},0'
    assert shown[5] == f'"{ROOT / "scripts" / "oculto.vbs"}" down'
    again = run()                                    # idempotente
    assert again.returncode == 0 and sorted(p.name for p in desktop.iterdir()) == names
    removed = run("-Uninstall")
    assert removed.returncode == 0 and list(desktop.iterdir()) == []
