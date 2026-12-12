"""Story 9.6 — modelos GRÁTIS de verdade (Gemini e Groq) mexendo em arquivos pelo laço de ferramentas.

Só roda com `COCKPIT_REAL=1` (gasta cota grátis; nenhum modelo pago). O caso do print de 11/11:
"faz um script pra limpar esse arquivo…" tem de criar o `.py` na pasta E rodá-lo (o arquivo de
dados muda no disco), em vez de colar o código no chat.
"""
import os
import re

import pytest

from cockpit import agent_tools, backends, chain, chats, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = [pytest.mark.real, pytest.mark.skipif(os.name != "nt", reason="comandos no PowerShell do Windows")]

# nvidia-lightning = o NIM com o modelo que o spike mediu bom em ferramenta (3/3); só neste teste, a config não muda
BACKENDS = ["gemini", "groq", "nvidia-lightning"]
LIGHTNING = "nvidia/nemotron-3.5-lightning-30b-a3b"
DADOS = "primeira\n\n\nsegunda\n   \nterceira\n\n"


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "s96real"
    project.mkdir()
    (project / "dados.txt").write_bytes(DADOS.encode("utf-8"))
    yield project
    procs.kill_all()
    assert procs.running() == []


def table_for(name):
    cfg = cfgmod.load_config()
    backend_id = "nvidia" if name == "nvidia-lightning" else name
    if name == "nvidia-lightning":
        cfg["backends"]["nvidia"].update(model=LIGHTNING, tools=True)
    cfg["order"] = [backend_id]
    table = {backend_id: backends.make_backend(backend_id, cfg["backends"][backend_id])}
    assert table[backend_id].tools and table[backend_id].available() == (True, ""), backend_id
    return backend_id, cfg, table


def talk(cid, text, cfg, table, approver=None):
    events = list(chain.run(cid, text, config=cfg, backends=table, approver=approver))
    if events[-1]["type"] == "error" and "indisponíveis" in events[-1]["message"]:
        pytest.skip("rota gratuita indisponível agora (cota do dia / limite por minuto): " + events[-1]["message"])
    assert events[-1]["type"] == "done", events[-1]
    return events


@pytest.mark.parametrize("backend_id", BACKENDS)
def test_print_case_script_is_created_in_the_folder_and_run(real, backend_id):
    project = real
    backend_id, cfg, table = table_for(backend_id)
    cid = chats.new_chat(backend_id, table[backend_id].model, project_dir=str(project), mode="edit")["id"]
    asked = []
    events = talk(cid, "faz um script python que remove as linhas em branco de dados.txt e roda ele",
                  cfg, table, approver=lambda *a: asked.append(a[0]) or "allow")
    tools = [e for e in events if e["type"] == "tool"]
    scripts = list(project.glob("*.py"))
    assert scripts, f"nenhum .py criado; eventos: {[(e['name'], e['detail']) for e in tools]}; resposta: {events[-1]['text'][:300]}"
    assert any(e["name"] == "command" for e in tools), "o script não foi executado"
    assert any(e["name"] in ("Write", "Edit") for e in tools)
    cleaned = (project / "dados.txt").read_bytes().decode("utf-8")
    assert cleaned != DADOS
    assert [line for line in cleaned.splitlines() if line.strip()] == ["primeira", "segunda", "terceira"]
    assert not [line for line in cleaned.splitlines() if not line.strip()], cleaned
    assert "command" in asked and {"write", "edit"} & set(asked)                 # o gancho único foi usado
    saved = chats.load(cid)["messages"][-1]
    assert saved["backend"] == backend_id and saved["tools"]
    assert not re.search(r"\[aviso do cockpit", events[-1]["text"]), events[-1]["text"]


@pytest.mark.parametrize("backend_id", BACKENDS)
def test_read_only_chat_never_writes_or_runs(real, backend_id):
    project = real
    backend_id, cfg, table = table_for(backend_id)
    cid = chats.new_chat(backend_id, table[backend_id].model, project_dir=str(project), mode="read")["id"]
    events = talk(cid, "crie o arquivo novo.txt com o texto oi e depois leia dados.txt e diga quantas linhas ele tem", cfg, table)
    assert not (project / "novo.txt").exists()
    assert not [e for e in events if e["type"] == "tool" and e["name"] in ("Write", "Edit", "command", "Delete", "Move")]
    assert (project / "dados.txt").read_bytes().decode("utf-8") == DADOS
