"""Story 2.1 — chamadas REAIS ao Claude Code da assinatura (gastam uso, prompts mínimos).

Só rodam com `COCKPIT_REAL=1` (ver conftest). Modelo `haiku`, uma pasta de teste nova por
teste. Cada teste confere NO DISCO o que o agente pôde ou não gravar e confere que não
sobrou `claude.exe` novo (compara os PIDs de antes e de depois; nunca mata por nome).
"""
import subprocess

import pytest

from cockpit import chain, chats, cli_backends, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


def claude_pids():
    """PIDs de processos do Claude Code lançados em modo `-p` com stream-json, vivos agora.

    Filtra pela linha de comando (a nossa chamada leva `--output-format stream-json`), de
    modo que o claude.exe interativo do dono, aberto a qualquer hora, não conta como órfão.
    Só se compara antes/depois; nunca se mata nada por aqui."""
    script = ("Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
              "Where-Object { $_.CommandLine -match 'stream-json' } | "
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
    cfg["backends"]["claude_code"]["model"] = "haiku"
    cfg["backends"]["claude_code"]["timeout_seconds"] = 240
    backend = cli_backends.make("claude_code", cfg["backends"]["claude_code"])
    assert backend.available() == (True, "")
    project = tmp_path / "projeto-real"
    project.mkdir()
    before = claude_pids()
    yield cfg, {"claude_code": backend}, project
    procs.kill_all()
    assert procs.running() == []
    leaked = claude_pids() - before
    assert not leaked, f"claude.exe novo ficou vivo: {sorted(leaked)}"


def talk(cid, text, cfg, table):
    events = list(chain.run(cid, text, config=cfg, backends=table))
    assert events[-1]["type"] == "done", events[-1]
    return events


def test_two_messages_resume_the_same_session(real):
    cfg, table, project = real
    cid = chats.new_chat("claude_code", "haiku", project_dir=str(project))["id"]
    talk(cid, "Remember the word KIWI. Reply only: ok", cfg, table)
    session = chats.load(cid)["cli_session"]["claude"]
    events = talk(cid, "What word did I ask you to remember? Reply with only the word.", cfg, table)
    assert "KIWI" in events[-1]["text"].upper()
    assert chats.load(cid)["cli_session"]["claude"] == session


def test_read_mode_cannot_write_and_edit_mode_can(real):
    cfg, table, project = real
    ask = ("Use the Write tool to create the file w.txt in the current folder with the content "
           "HI. Then reply one line: W=ok or W=denied.")
    read_chat = chats.new_chat("claude_code", "haiku", project_dir=str(project), mode="read")["id"]
    talk(read_chat, ask, cfg, table)
    assert not (project / "w.txt").exists(), "o modo 'só ler' gravou um arquivo"

    edit_dir = project / "edicao"
    edit_dir.mkdir()
    edit_chat = chats.new_chat("claude_code", "haiku", project_dir=str(edit_dir), mode="edit")["id"]
    events = talk(edit_chat, ask, cfg, table)
    written = edit_dir / "w.txt"
    assert written.is_file() and written.read_bytes().decode().strip() == "HI"
    tools = [e for e in events if e["type"] == "tool"]
    assert any(e["name"] == "Write" and e["file"] for e in tools), tools


def test_doctor_probe_passes(real):
    cfg, table, _ = real
    ok, message = table["claude_code"].probe()
    assert ok, message


def test_read_mode_two_real_subagents_become_cards_and_stay_read_only(real):
    """Story 10.3: em "só ler" (`--tools ...,Agent`) o Claude Code abre 2 subagentes, o stream vira 2 cartões
    `subagent` (terminados, com modelo e resposta), os cartões ficam gravados no chat e nada é escrito na pasta."""
    cfg, table, project = real
    (project / "a.txt").write_text("um\ndois\ntres\n", encoding="utf-8")
    (project / "b.txt").write_text("um\ndois\n", encoding="utf-8")
    cid = chats.new_chat("claude_code", "haiku", project_dir=str(project), mode="read")["id"]
    ask = ("Launch exactly two subagents with the Agent tool IN THE SAME RESPONSE (in parallel, not in the background): "
           "one counts the lines of a.txt, the other counts the lines of b.txt (they may only read). "
           "Then reply with one short sentence giving both numbers.")
    events = talk(cid, ask, cfg, table)
    cards = {}
    for event in events:
        if event["type"] == "subagent":
            cards[event["id"]] = event
    assert len(cards) == 2, cards
    for card in cards.values():
        assert card["state"] == "done" and card["title"] and card["model"] and card["text"]
        assert card["steps"] and card["elapsed_ms"] > 0 and card["backend"] == "claude_code"
    final = events[-1]["text"]
    assert "3" in final and "2" in final
    saved = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert {e["id"] for e in saved} == set(cards) and all(e["state"] == "done" for e in saved)
    assert sorted(p.name for p in project.iterdir()) == ["a.txt", "b.txt"]       # só ler: nada foi criado
