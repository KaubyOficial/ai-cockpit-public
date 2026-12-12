"""Story 9.7 — "pode editar pedindo" DE VERDADE: Claude Code (assinatura, haiku) e Groq (grátis).

Só roda com `COCKPIT_REAL=1`. O teste faz o papel da tela: lê o cartão em `GET /api/chats/<id>`
(`pending_approvals`) e responde por `POST /api/chats/<id>/approval`. A 1ª escrita é permitida (no Claude
Code, depois de uma espera de 70 s, para provar que a espera longa da ponte MCP não estoura); qualquer
pedido seguinte é negado, então o 2º arquivo não pode existir.
"""
import http.client
import json
import os
import threading
import time

import pytest

from cockpit import backends, logsetup, procs, server
from cockpit import config as cfgmod
from conftest import REAL_HOME
from test_server import call as http_call
from test_server import sse

pytestmark = [pytest.mark.real, pytest.mark.skipif(os.name != "nt", reason="Windows")]
PORT = 5472


@pytest.fixture
def real_server(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    logsetup.setup_logging()
    cfg = cfgmod.load_config()
    cfg["backends"]["claude_code"]["model"] = "haiku"
    cfg["backends"]["claude_code"]["timeout_seconds"] = 600
    cfg["order"] = ["claude_code"]
    web = tmp_path / "web"
    web.mkdir()
    project = tmp_path / "s97real"
    project.mkdir()
    httpd = server.make_server(PORT, config=cfg, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield cfg, project
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)
    procs.kill_all()
    assert procs.running() == []


def api(method, path, body=None):
    status, _, text = http_call(method, path, body, port=PORT)
    return status, json.loads(text)


def play_owner(cid, first_delay, log):
    """A "tela": permite o 1º cartão (depois de `first_delay` s) e nega todos os outros."""
    answered = set()
    end = time.monotonic() + 540
    started = None
    while time.monotonic() < end:
        state = api("GET", f"/api/chats/{cid}")[1]
        for card in state["pending_approvals"]:
            if card["id"] in answered:
                continue
            if not answered:
                started = started or time.monotonic()
                if time.monotonic() - started < first_delay:
                    continue
            answer = "allow" if not answered else "deny"
            status, _ = api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": answer})
            log.append((answer, status, card["action"], card["target"] or card["detail"]))
            answered.add(card["id"])
        if not state["running"] and answered:
            return
        time.sleep(0.5)


def run_case(cfg, project, backend_id, model, first_delay):
    cid = api("POST", "/api/chats", {"backend": backend_id, "model": model, "project_dir": str(project), "mode": "ask"})[1]["id"]
    out, log = {}, []
    body = json.dumps({"text": "Use the Write tool to create a file named a.txt containing the word hello. "
                               "Then use the Write tool to create a file named b.txt containing the word world. "
                               "Then say done."})

    def post():
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=600)  # o stream é longo: sem o prazo de 15 s do helper
        conn.request("POST", f"/api/chats/{cid}/messages", body, {"Content-Type": "application/json"})
        out["text"] = conn.getresponse().read().decode("utf-8")
    sender = threading.Thread(target=post)
    sender.start()
    owner = threading.Thread(target=play_owner, args=(cid, first_delay, log))
    owner.start()
    sender.join(580)
    owner.join(30)
    assert not sender.is_alive()
    return sse(out["text"], status=True), log


def test_claude_code_ask_mode_allow_after_a_long_wait_then_deny(real_server):
    cfg, project = real_server
    events, log = run_case(cfg, project, "claude_code", "haiku", first_delay=70)
    kinds = [k for k, _ in events]
    cards = [d for k, d in events if k == "approval"]
    assert cards and cards[0]["action"] == "write" and cards[0]["target"].endswith("a.txt"), (log, kinds)
    assert log[0][:2] == ("allow", 200) and all(a == "deny" for a, *_ in log[1:])
    assert (project / "a.txt").read_text(encoding="utf-8").strip() == "hello"
    assert not (project / "b.txt").exists()
    assert kinds[-1] == "done" and "aprovacao" in [d["phase"] for k, d in events if k == "status"]
    assert events[-1][1]["backend"] == "claude_code" and isinstance(events[-1][1]["elapsed_ms"], int)


def test_groq_ask_mode_allow_then_deny(real_server):
    cfg, project = real_server
    cfg["order"] = ["groq"]
    events, log = run_case(cfg, project, "groq", cfg["backends"]["groq"]["model"], first_delay=0)
    kinds = [k for k, _ in events]
    if kinds[-1] == "error":
        pytest.skip("Groq indisponível agora (limite por minuto): " + events[-1][1]["message"])
    cards = [d for k, d in events if k == "approval"]
    assert cards and cards[0]["action"] == "write" and log[0][:2] == ("allow", 200), (log, kinds)
    assert all(a == "deny" for a, *_ in log[1:])
    assert (project / "a.txt").read_text(encoding="utf-8").strip() == "hello"
    assert not (project / "b.txt").exists() and kinds[-1] == "done"
