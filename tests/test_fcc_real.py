"""Story 2.3 — integração REAL: Claude Code -> FCC -> NVIDIA NIM (provedor grátis).

Só roda com `COCKPIT_REAL=1` (ver conftest). Sobe o `fcc-server` de verdade numa porta livre
(nunca a 8082, para não esbarrar num FCC do dono), conversa 2 mensagens pelo
`claude_code_fcc` numa pasta descartável, 1 pelo chat simples `fcc`, derruba o FCC e confere
que não sobrou `claude.exe` (modo -p) nem processo do FCC novo (compara PIDs de antes e de
depois; nunca mata por nome). A chave do NIM vem de `~/.secrets/nvidia.key` e não é impressa.
"""
import json
import socket
import subprocess

import pytest

from cockpit import backends, chain, chats, cli_backends, fcc, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real

SCRIPT = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -in 'claude.exe','fcc-server.exe',"
          "'python.exe' -and $_.CommandLine -match 'stream-json|free_claude_code|fcc-server' } | "
          "ForEach-Object { $_.ProcessId }")


def tracked_pids():
    """PIDs vivos de `claude -p` (stream-json) e do FCC (launcher e Python dele)."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command", SCRIPT],
                         capture_output=True, text=True, timeout=60).stdout
    return {int(line) for line in out.split() if line.strip().isdigit()}


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)  # a chave do NIM e o login estão no home verdadeiro
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = cfgmod.load_config()
    cfg["backends"]["claude_code_fcc"]["base_url"] = f"http://127.0.0.1:{port}"
    cfg["backends"]["fcc"]["base_url"] = f"http://127.0.0.1:{port}/v1"
    cfg["backends"]["claude_code_fcc"]["timeout_seconds"] = 420
    cfg["backends"]["fcc"]["timeout_seconds"] = 420
    table = {bid: backends.make_backend(bid, cfg["backends"][bid]) for bid in ("claude_code_fcc", "fcc")}
    settings = fcc.Settings.from_config(cfg)
    project = tmp_path / "projeto-real"
    project.mkdir()
    before = tracked_pids()
    yield cfg, table, settings, project
    fcc.stop(settings)
    procs.kill_all()
    assert procs.running() == []
    leaked = tracked_pids() - before
    assert not leaked, f"processo novo ficou vivo: {sorted(leaked)}"
    assert fcc.healthy(settings.base_url) is False


def test_claude_code_through_fcc_with_nvidia_nim_and_no_orphans(real):
    cfg, table, settings, project = real
    backend = table["claude_code_fcc"]
    assert backend.available() == (False, "FCC desligado")  # antes de subir: cinza

    current = fcc.start(settings)
    assert current["state"] == "rodando" and backend.available() == (True, "")

    cid = chats.new_chat("claude_code_fcc", backend.model, project_dir=str(project))["id"]
    first = list(chain.run(cid, "Remember the word KIWI. Reply only: ok", config=cfg, backends=table))
    assert first[-1]["type"] == "done", first[-1]
    session = chats.load(cid)["cli_session"]["claude_fcc"]
    second = list(chain.run(cid, "What word did I ask you to remember? Reply with only the word.",
                            config=cfg, backends=table))
    assert second[-1]["type"] == "done", second[-1]
    assert "KIWI" in second[-1]["text"].upper()
    assert chats.load(cid)["cli_session"]["claude_fcc"] == session
    assert second[-1]["backend"] == "claude_code_fcc" and second[-1]["model"] == backend.model
    # a subscrição não foi tocada: nenhuma pausa nem sessão "claude"
    assert backends.layer.cooldown_until("claude") is None
    assert "claude" not in chats.load(cid)["cli_session"]

    # o FCC viu os pedidos: a prova de que passou por ele está no log do próprio servidor
    log = (cfgmod.paths.logs_dir() / "fcc.out.log").read_bytes().decode("utf-8", errors="replace")
    assert log.count("POST /v1/messages") >= 2

    chat_backend = table["fcc"]
    cid2 = chats.new_chat("fcc", chat_backend.model)["id"]
    simple = list(chain.run(cid2, "Reply with the single word PONG", config=cfg, backends=table))
    assert simple[-1]["type"] == "done" and "PONG" in simple[-1]["text"].upper(), simple[-1]
    assert "POST /v1/chat/completions" in (cfgmod.paths.logs_dir() / "fcc.out.log").read_bytes().decode(
        "utf-8", errors="replace")

    stopped, _ = fcc.stop(settings)
    assert stopped and fcc.status(settings)["state"] == "parado"
    assert backend.available() == (False, "FCC desligado")
