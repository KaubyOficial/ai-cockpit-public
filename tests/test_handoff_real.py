"""Story 2.4 — conversa REAL com troca de backend (gasta uso: Claude Code haiku + Gemini).

Só roda com `COCKPIT_REAL=1`. Fato dito ao Claude Code é respondido pelo Gemini depois da
troca (CLI -> HTTP) e, de volta ao Claude Code, ele sabe o fato novo dito só ao Gemini
(retoma a sessão + resumo do que não viu). Confere que não sobrou `claude.exe` novo.
"""
import pytest

from cockpit import backends, chain, chats, cli_backends, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME
from test_claude_code_real import claude_pids

pytestmark = pytest.mark.real


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["order"] = ["gemini"]
    cfg["backends"]["claude_code"]["model"] = "haiku"
    cfg["backends"]["claude_code"]["timeout_seconds"] = 240
    table = {bid: backends.make_backend(bid, cfg["backends"][bid]) for bid in ("claude_code", "gemini")}
    for backend in table.values():
        assert backend.available() == (True, ""), backend.id
    project = tmp_path / "projeto-handoff"
    project.mkdir()
    before = claude_pids()
    yield cfg, table, project
    procs.kill_all()
    assert procs.running() == []
    leaked = claude_pids() - before
    assert not leaked, f"claude.exe novo ficou vivo: {sorted(leaked)}"


def talk(cid, text, cfg, table):
    events = list(chain.run(cid, text, config=cfg, backends=table))
    assert events[-1]["type"] == "done", events[-1]
    assert events[-1]["backend"] == chats.load(cid)["backend"]
    return events


def switch(cid, backend_id, table):
    chats.set_fields(cid, backend=backend_id, model=table[backend_id].model)


def test_secret_number_survives_the_switch_to_gemini_and_back(real):
    cfg, table, project = real
    cid = chats.new_chat("claude_code", "haiku", project_dir=str(project))["id"]
    talk(cid, "O número secreto é 7341. Responda apenas: ok", cfg, table)

    switch(cid, "gemini", table)
    events = talk(cid, "Lembre também desta palavra: ABACAXI. Agora responda só com o número "
                       "secreto que eu disse antes.", cfg, table)
    handoff_event = [e for e in events if e["type"] == "handoff"]
    assert handoff_event and handoff_event[0]["from"] == "claude_code" and handoff_event[0]["to"] == "gemini"
    assert "7341" in events[-1]["text"], events[-1]["text"]

    session = chats.load(cid)["cli_session"]["claude"]

    switch(cid, "claude_code", table)
    events = talk(cid, "Qual é a palavra secreta? E o número secreto? Responda só com os dois.", cfg, table)
    answer = events[-1]["text"].upper()
    assert "ABACAXI" in answer and "7341" in answer, answer
    assert [e["via"] for e in events if e["type"] == "handoff"] == ["prompt"]
    assert chats.load(cid)["cli_session"]["claude"] == session  # retomou a mesma sessão
