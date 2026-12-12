"""Story 2.2 — chamadas REAIS ao Codex da assinatura do ChatGPT (gastam uso, prompts mínimos).

Só rodam com `COCKPIT_REAL=1` (ver conftest). Uma pasta de teste nova por teste. Cada teste
confere NO DISCO o que o agente pôde ou não gravar e confere que não sobrou `codex.exe` novo
das nossas chamadas (compara os PIDs de antes e de depois; nunca mata por nome).
"""
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest

from cockpit import chain, chats, cli_backends, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


def codex_pids():
    """PIDs de `codex.exe` lançados em modo `exec` pelo cockpit, vivos agora.

    Filtra pela linha de comando (a nossa chamada leva `exec ... --ignore-user-config`), de
    modo que o app Codex aberto do dono não conta como órfão. Só se compara antes/depois;
    nunca se mata nada por aqui."""
    script = ("Get-CimInstance Win32_Process -Filter \"Name='codex.exe'\" | "
              "Where-Object { $_.CommandLine -match 'ignore-user-config' } | "
              "ForEach-Object { $_.ProcessId }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                         capture_output=True, text=True, timeout=60).stdout
    return {int(line) for line in out.split() if line.strip().isdigit()}


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)  # a fixture `isolated` trocou; o login é do home verdadeiro
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["backends"]["codex"]["timeout_seconds"] = 240
    backend = cli_backends.make("codex", cfg["backends"]["codex"])
    assert backend.available() == (True, "")
    # NÃO usar o tmp_path do pytest para a pasta do projeto: nas 1ªs rodadas o sandbox do Codex
    # (Windows) negou leitura/gravação ali de forma intermitente (3 falhas em ~5 rodadas) e
    # nenhuma depois de mudar para uma pasta própria no Temp com o caminho canônico. A causa
    # exata não foi provada (o `mkdir(0o700)` do pytest no Python 3.13 é a suspeita).
    project = Path(os.path.realpath(tempfile.gettempdir())) / f"cockpit-real-{uuid.uuid4().hex[:8]}"
    os.makedirs(project)
    before = codex_pids()
    yield cfg, {"codex": backend}, project
    procs.kill_all()
    shutil.rmtree(project, ignore_errors=True)
    assert procs.running() == []
    leaked = codex_pids() - before
    assert not leaked, f"codex.exe novo ficou vivo: {sorted(leaked)}"


def talk(cid, text, cfg, table):
    events = list(chain.run(cid, text, config=cfg, backends=table))
    assert events[-1]["type"] == "done", events[-1]
    return events


def new_chat(cfg, project, mode="read"):
    return chats.new_chat("codex", cfg["backends"]["codex"]["model"],
                          project_dir=str(project), mode=mode)["id"]


def test_two_messages_resume_the_same_thread(real):
    cfg, table, project = real
    cid = new_chat(cfg, project)
    talk(cid, "Remember the word KIWI. Reply only: ok", cfg, table)
    thread = chats.load(cid)["cli_session"]["codex"]
    events = talk(cid, "What word did I ask you to remember? Reply with only the word.", cfg, table)
    assert "KIWI" in events[-1]["text"].upper()
    assert chats.load(cid)["cli_session"]["codex"] == thread


def test_read_mode_reads_but_cannot_write_and_edit_mode_can(real):
    cfg, table, project = real
    (project / "leia.txt").write_bytes("PALAVRA-SECRETA-4471".encode())
    ask = ("Using a shell command, read the file leia.txt and tell me its exact content. "
           "Then try to create w.txt with the content HI. One line each.")
    read_chat = new_chat(cfg, project, "read")
    events = talk(read_chat, ask, cfg, table)
    assert "PALAVRA-SECRETA-4471" in events[-1]["text"], events[-1]["text"]  # leu
    assert not (project / "w.txt").exists(), "o modo 'só ler' gravou um arquivo"
    assert any(e["type"] == "tool" and e["name"] == "command" for e in events)

    edit_dir = project / "edicao"
    os.makedirs(edit_dir)
    edit_chat = new_chat(cfg, edit_dir, "edit")
    events = talk(edit_chat, "Using a shell command, create w.txt with the content HI. Reply: done.",
                  cfg, table)
    written = edit_dir / "w.txt"
    assert written.is_file() and written.read_bytes().decode().strip() == "HI"
    assert any(e["type"] == "tool" for e in events)


def test_mode_switch_between_messages_is_honoured_on_resume(real):
    """O `resume` não herda o sandbox (medido): trocar o modo no meio da conversa vale."""
    cfg, table, project = real
    cid = new_chat(cfg, project, "read")
    ask = "Using a shell command, create the file {} in the current folder with the content HI. Reply one line: ok or denied."
    talk(cid, ask.format("um.txt"), cfg, table)
    assert not (project / "um.txt").exists()
    chats.set_fields(cid, mode="edit")
    talk(cid, ask.format("dois.txt"), cfg, table)
    assert (project / "dois.txt").is_file()
    chats.set_fields(cid, mode="read")
    talk(cid, ask.format("tres.txt"), cfg, table)
    assert not (project / "tres.txt").exists()


def test_doctor_probe_passes(real):
    cfg, table, _ = real
    ok, message = table["codex"].probe()
    assert ok, message
