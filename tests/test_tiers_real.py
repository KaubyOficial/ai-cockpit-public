"""Story 10.2 — trocar o NÍVEL no meio da conversa, de verdade (gasta uso da assinatura e 1 modelo grátis).

Só roda com `COCKPIT_REAL=1` (ver conftest). Claude Code: haiku -> sonnet na MESMA sessão (`--resume` com
`--model` novo); Groq (grátis): gpt-oss-20b -> gpt-oss-120b (só muda o `model` da próxima chamada).
Nada pago é chamado.
"""
import subprocess

import pytest

from cockpit import backends as backends_mod
from cockpit import chain, chats, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


def claude_pids():
    """PIDs de `claude -p` com stream-json vivos agora (só se compara antes/depois; nunca se mata por nome)."""
    script = ("Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\" | "
              "Where-Object { $_.CommandLine -match 'stream-json' } | "
              "ForEach-Object { $_.ProcessId }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                         capture_output=True, text=True, timeout=60).stdout
    return {int(line) for line in out.split() if line.strip().isdigit()}


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)   # login e chaves são do home verdadeiro
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["order"] = []   # sem fallback: se o backend falhar, o teste mostra a falha em vez de chamar outro
    cfg["backends"]["claude_code"]["timeout_seconds"] = 240
    before = claude_pids()
    yield cfg, backends_mod.load_backends(cfg), tmp_path
    procs.kill_all()
    assert procs.running() == []
    assert not (claude_pids() - before), "claude.exe novo ficou vivo"


def talk(cid, text, cfg, table):
    events = [e for e in chain.run(cid, text, config=cfg, backends=table) if e["type"] != "status"]
    assert events[-1]["type"] == "done", events[-1]
    return events[-1]


def test_real_claude_code_tier_switch_keeps_the_session(real):
    cfg, table, tmp = real
    project = tmp / "projeto"
    project.mkdir()
    cid = chats.new_chat("claude_code", "claude-sonnet-5-5", project_dir=str(project), tier="simples")["id"]
    first = talk(cid, "Remember the word KIWI. Reply only: ok", cfg, table)
    assert first["model"] == "claude-haiku-5-5" and first["tier"] == "simples"
    session = chats.load(cid)["cli_session"]["claude"]

    chats.set_fields(cid, tier="dia")   # o mesmo que o PATCH da tela
    second = talk(cid, "What word did I ask you to remember? Reply with only the word.", cfg, table)
    assert "KIWI" in second["text"].upper()                       # a conversa continuou
    assert second["model"] == "claude-sonnet-5-5" and second["tier"] == "dia"   # o modelo que respondeu mudou
    chat = chats.load(cid)
    assert chat["cli_session"]["claude"] == session               # mesma sessão
    assert chat["model"] == "claude-sonnet-5-5"
    assert [m["model"] for m in chat["messages"] if m["role"] == "assistant"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]


def test_real_groq_tier_switch_changes_the_model_of_the_next_call(real):
    cfg, table, _tmp = real
    cid = chats.new_chat("groq", cfg["backends"]["groq"]["model"], tier="simples")["id"]
    first = talk(cid, "Remember the word KIWI. Reply only: ok", cfg, table)
    assert first["model"].startswith("openai/gpt-oss-20b"), first["model"]
    chats.set_fields(cid, tier="dia")
    second = talk(cid, "What word did I ask you to remember? Reply with only the word.", cfg, table)
    assert second["model"].startswith("openai/gpt-oss-120b"), second["model"]
    assert "KIWI" in second["text"].upper()          # o histórico do cockpit vai junto
    assert chats.load(cid)["model"] == second["model"]
