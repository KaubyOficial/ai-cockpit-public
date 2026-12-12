"""Story 10.4 — `delegar` com modelos GRÁTIS de verdade (Groq e Gemini). Só roda com `COCKPIT_REAL=1` (gasta cota
grátis; nenhum modelo pago). Os subagentes lêem arquivos da pasta pelo laço de ferramentas e voltam o texto final."""
import os
import threading

import pytest

from cockpit import agent_tools, backends, chain, chats, procs, subagents
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = [pytest.mark.real]


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "s104real"
    project.mkdir()
    (project / "a.txt").write_bytes(b"um\ndois\ntres\n")
    (project / "b.txt").write_bytes(b"alfa\nbeta\n")
    yield project
    procs.kill_all()
    assert procs.running() == []


def table():
    cfg = cfgmod.load_config()
    cfg["order"] = ["groq", "gemini"]
    result = {bid: backends.make_backend(bid, cfg["backends"][bid]) for bid in ("groq", "gemini")}
    for bid, backend in result.items():
        assert backend.tools and backend.available() == (True, ""), bid
    return cfg, result


def skip_if_unavailable(card_or_events):
    items = card_or_events if isinstance(card_or_events, list) else [card_or_events]
    for item in items:
        text = f"{item.get('reason', '')} {item.get('message', '')}"
        if item.get("state") == "failed" or item.get("type") == "error":
            if "indispon" in text or "429" in text or "cota" in text or "limite" in text or "503" in text:
                pytest.skip("rota gratuita indisponível agora: " + text[:200])


def test_two_real_free_subagents_run_in_parallel_and_return_their_counts(real):
    cfg, backends_ = table()
    cid = chats.new_chat("groq", backends_["groq"].model, project_dir=str(real), mode="read")["id"]
    chat = chats.load(cid)
    delegator = chain._new_delegator(chat, cid, "read", cfg, backends_, None, agent_tools.begin(cid),
                                     agent_tools.MessageClock(300))
    entries = delegator.parse({"tarefas": [
        {"titulo": "Linhas de a.txt", "backend": "gemini", "nivel": "simples",
         "instrucao": "Leia a.txt com ler_arquivo e responda SÓ com o número de linhas dele."},
        {"titulo": "Linhas de b.txt", "backend": "groq",
         "instrucao": "Leia b.txt com ler_arquivo e responda SÓ com o número de linhas dele."}]})
    events = []
    results = delegator.run_sync(entries, events.append)
    cards = {}
    for e in events:
        cards[e["id"]] = e
    skip_if_unavailable(list(cards.values()))
    by_title = {c["title"]: c for c in cards.values()}
    assert by_title["Linhas de a.txt"]["state"] == "done" and by_title["Linhas de b.txt"]["state"] == "done", by_title
    assert by_title["Linhas de a.txt"]["backend"] == "gemini" and by_title["Linhas de b.txt"]["backend"] == "groq"
    assert "3" in by_title["Linhas de a.txt"]["text"] and "2" in by_title["Linhas de b.txt"]["text"]
    assert any(s["label"].startswith("lendo") and s["ok"] is True for s in by_title["Linhas de a.txt"]["steps"])
    assert [r["state"] for r in results] == ["done", "done"]
    assert not [t for t in threading.enumerate() if t.name.startswith("subagent-")]


def test_a_real_free_model_delegates_through_the_tool_loop(real):
    cfg, backends_ = table()
    cid = chats.new_chat("groq", backends_["groq"].model, project_dir=str(real), mode="read")["id"]
    text = ("Use a ferramenta delegar UMA vez com duas tarefas: (1) titulo 'a', backend 'gemini', nivel 'simples', "
            "instrucao 'Leia a.txt e diga quantas linhas tem.'; (2) titulo 'b', backend 'groq', instrucao 'Leia b.txt "
            "e diga quantas linhas tem.'. Depois some os dois números e responda só com a soma.")
    events = list(chain.run(cid, text, config=cfg, backends=backends_))
    skip_if_unavailable(events[-1:])
    cards = {}
    for e in events:
        if e["type"] == "subagent":
            cards[e["id"]] = e
    assert events[-1]["type"] == "done", events[-1]
    if not cards:
        pytest.skip("o modelo grátis não chamou delegar desta vez (comportamento de modelo): " + events[-1]["text"][:200])
    assert len(cards) >= 2 and all(c["state"] in ("done", "failed") for c in cards.values())
    assert {"gemini", "groq"} <= {c["backend"] for c in cards.values()}
    saved = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert len(saved) == len(cards)
