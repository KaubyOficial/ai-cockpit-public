"""Story 4.3 — ai-memory REAL (servidor de verdade, 127.0.0.1:49374). Só com `COCKPIT_REAL=1`.

Usa um projeto descartável (pasta `Cockpit MemTest <aleatório>`, com maiúscula e espaço de
propósito, para provar o critério de nome que o servidor usa) e o apaga no fim com `ai-memory purge-project`
(só esse projeto). Se o servidor não estiver de pé, sobe um (escondido, com `LLM_API_KEY` do
Groq só no ambiente do filho) e o derruba pelo PRÓPRIO PID no fim; se já estiver de pé, usa e
deixa como estava. Nenhum backend de IA real é chamado: as respostas dos backends são roteirizadas;
o que é real aqui é a memória.
"""
import json
import os
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest

from cockpit import chain, chats, memory
from cockpit import config as cfgmod
from conftest import REAL_AI_MEMORY_DIR, REAL_HOME
from test_memory import Recorder

pytestmark = pytest.mark.real

WORKSPACE = "default"


def _expand(path):
    return os.path.expandvars(path)


def _get(cfg, path):
    request = urllib.request.Request(cfg["base_url"] + path, headers={
        "Authorization": "Bearer " + memory._token()})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


@pytest.fixture
def mem(tmp_path, monkeypatch):
    """(config, projeto, pasta): servidor de pé, token real, projeto descartável limpo no fim."""
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_MEMORY_DATA_DIR", REAL_AI_MEMORY_DIR)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["memory"]["record_every_n"] = 2
    settings = memory.settings(cfg)
    exe = _expand(settings["exe"])
    started = None
    if not memory.healthy(cfg):
        env = dict(os.environ)
        env["LLM_API_KEY"] = (Path(REAL_HOME) / ".secrets" / "groq.key").read_bytes().decode().strip()
        started = subprocess.Popen(
            [exe, "serve", "--transport", "http", "--enable-api"], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in range(120):
            if memory.healthy(cfg, timeout=1.0):
                break
            time.sleep(0.5)
        assert memory.healthy(cfg), "o ai-memory não subiu em 60 s"
    tag = uuid.uuid4().hex[:8]
    project_dir = tmp_path / f"Cockpit MemTest {tag}"
    project_dir.mkdir()
    project = project_dir.name   # o servidor usa o nome da pasta como está (com espaço e maiúscula)
    yield cfg, project, str(project_dir), tag
    # limpeza: só o projeto descartável
    subprocess.run([exe, "purge-project", "--workspace", WORKSPACE, "--project", project,
                    "--confirm"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    if started is not None:
        started.terminate()
        try:
            started.wait(15)
        except subprocess.TimeoutExpired:
            started.kill()


def world_for(cfg, tmp_path):
    table = {}
    for bid, c in cfg["backends"].items():
        if c.get("kind", "http") == "http":
            table[bid] = Recorder(bid, c)
    return table


def talk(cfg, table, cid, text):
    events = list(chain.run(cid, text, config=cfg, backends=table))
    for thread in threading.enumerate():
        if thread.name.startswith("memory-record-"):
            thread.join(30)
    return events


@pytest.fixture
def table(mem, monkeypatch):
    cfg = mem[0]
    result = world_for(cfg, None)
    for backend in result.values():           # sem chave real: o teste não fala com provedor
        backend.available = lambda: (True, "")
    return result


def test_agreement_in_one_chat_is_injected_in_a_new_chat_same_folder(mem, table):
    cfg, project, folder, tag = mem
    assert memory.project_for(folder, memory.settings(cfg)) == (WORKSPACE, project)
    fact = f"ZEBRA-{tag.upper()}"
    table["gemini"].answers = [f"Combinado: o codigo secreto do projeto e {fact}."]
    a = chats.new_chat("gemini", "m", project_dir=folder)["id"]
    talk(cfg, table, a, "vamos combinar o codigo secreto do projeto")
    assert chats.load(a)["memory"]["state"] == "on", chats.load(a)["memory"]
    assert memory.close_chat(a, cfg) is True                    # fecha a sessão (abre handoff)
    mem_a = chats.load(a)["memory"]
    assert mem_a["open"] is False and mem_a["recorded_at"]

    b = chats.new_chat("groq", "m", project_dir=folder)["id"]
    events = talk(cfg, table, b, "qual era o codigo secreto mesmo?")
    system = table["groq"].systems[0]
    assert fact in system, system
    assert [e for e in events if e["type"] == "memory"][0]["state"] == "on"
    assert len(system) <= cfg["memory"]["max_context_chars"]
    print("\n--- SISTEMA INJETADO NO CHAT NOVO (trecho) ---\n" + system[:900] + "\n---")


def test_api_chat_and_cli_style_hook_land_in_the_same_project(mem, table):
    """O hook de CLI manda só `cwd`; o servidor deriva workspace/projeto. O chat de API manda
    workspace/projeto calculados aqui. Têm de cair no MESMO projeto."""
    cfg, project, folder, tag = mem
    settings = memory.settings(cfg)
    workspace, mine = memory.project_for(folder, settings)
    cwd = urllib.parse.quote(folder, safe="")
    item = {"url": f"/hook?event=session-start&agent=claude-code&cwd={cwd}&session_id=cli-{tag}",
            "body": {"session_id": f"cli-{tag}", "cwd": folder}}
    request = urllib.request.Request(
        cfg["memory"]["base_url"] + "/hook/batch", data=json.dumps([item]).encode(), method="POST",
        headers={"Authorization": "Bearer " + memory._token(), "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        assert json.loads(response.read())["accepted"] == 1
    chat = chats.new_chat("gemini", "m", project_dir=folder)["id"]
    talk(cfg, table, chat, "oi")
    projects = [p for p in _get(cfg["memory"], "/api/v1/projects") if tag in p["project_name"]]
    assert [(p["workspace_name"], p["project_name"]) for p in projects] == [(workspace, mine)]
    assert projects[0]["session_count"] >= 2     # a do CLI (só cwd) e a do chat de API


def test_open_handoff_is_listed_without_being_consumed(mem, table):
    cfg, project, folder, tag = mem
    a = chats.new_chat("gemini", "m", project_dir=folder)["id"]
    talk(cfg, table, a, "primeira conversa")
    memory.close_chat(a, cfg)
    scope = f"/api/v1/workspaces/{WORKSPACE}/projects/{urllib.parse.quote(project)}/handoffs?state=open"
    before = _get(cfg["memory"], scope)["handoffs"]
    assert before and before[0]["state"] == "open"
    for _ in range(2):                           # dois chats novos leem; o handoff continua aberto
        cid = chats.new_chat("gemini", "m", project_dir=folder)["id"]
        talk(cfg, table, cid, "e agora?")
    after = _get(cfg["memory"], scope)["handoffs"]
    assert [h["id"] for h in after] == [h["id"] for h in before]


def test_memory_off_with_server_unreachable_chat_still_answers(mem, table):
    cfg, project, folder, tag = mem
    cfg["memory"]["base_url"] = "http://127.0.0.1:9"        # nada escuta aqui
    assert memory.status(cfg)["state"] == "off"
    cid = chats.new_chat("gemini", "m", project_dir=folder)["id"]
    events = talk(cfg, table, cid, "oi")
    assert events[-1]["type"] == "done"
    off = [e for e in events if e["type"] == "memory"]
    assert off[0]["state"] == "off" and off[0]["label"] == "memória desligada"
    assert table["gemini"].systems == [None]
    print("\n--- evento:", off[0], "| chat.memory:", chats.load(cid)["memory"])
