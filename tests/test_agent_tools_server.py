"""Story 9.6 pela porta HTTP: capacidade `tools` em /api/backends e /api/config, modo `ask`,
eventos `tool` no SSE de um backend HTTP com ferramentas e o "Parar" (cliente some)."""
import json
import socket
import threading
import time

import pytest

from cockpit import agent_tools, backends, chats, logsetup, procs, server
from cockpit import config as cfgmod
from test_server import (PORT, all_keys, call, cfg, cfg_dir, jcall, layer_state, new_chat, real_srv,  # noqa: F401
                         sse, web)


def test_backends_report_which_ones_edit_files(real_srv):
    status, data = jcall("GET", "/api/backends")
    assert status == 200
    assert {bid: data[bid]["tools"] for bid in ("gemini", "groq", "anthropic", "api", "nvidia", "openrouter", "fcc",
                                                "claude_code", "codex")} == {
        "gemini": True, "groq": True, "anthropic": True, "api": True, "nvidia": False, "openrouter": False,
        "fcc": False, "claude_code": True, "codex": True}
    assert "secret-" not in json.dumps(data)


def test_tools_flag_is_editable_by_put_config_and_must_be_boolean(real_srv, cfg_dir):
    status, data = jcall("PUT", "/api/config", {"backends": {"nvidia": {"tools": True}}})
    assert status == 200 and data["backends"]["nvidia"]["tools"] is True
    assert jcall("GET", "/api/backends")[1]["nvidia"]["tools"] is True
    before = (cfg_dir / "local.json").read_bytes()
    for bad in ("sim", 1, None):
        status, data = jcall("PUT", "/api/config", {"backends": {"gemini": {"tools": bad}}})
        assert status == 400 and "true/false" in data["error"]
    assert (cfg_dir / "local.json").read_bytes() == before
    assert jcall("PUT", "/api/config", {"backends": {"nvidia": {"tools": False}}})[1]["backends"]["nvidia"]["tools"] is False


def test_ask_mode_is_accepted_by_post_and_patch(real_srv):
    chat = new_chat(mode="ask")
    assert chat["mode"] == "ask"
    cid = new_chat()["id"]
    for mode in ("ask", "edit", "read"):
        status, got = jcall("PATCH", f"/api/chats/{cid}", {"mode": mode})
        assert status == 200 and got["mode"] == mode
    assert jcall("PATCH", f"/api/chats/{cid}", {"mode": "write"})[0] == 400


def _server(cfg, web):
    logsetup.setup_logging()
    httpd = server.make_server(PORT, config=cfg, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _stop(httpd, thread):
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


def _model(script):
    calls = []

    def route(provider, messages, **kwargs):
        calls.append((provider, messages, kwargs))
        item = script.pop(0)
        return item(provider, messages, kwargs) if callable(item) else item
    return route, calls


def _turn(name, **arguments):
    return {"text": "", "model": "m", "usage": {"input_tokens": 3, "output_tokens": 1}, "assistant": {"role": "assistant"},
            "tool_calls": [{"id": "t1", "name": name, "arguments": arguments}]}


def test_sse_carries_tool_events_in_the_claude_code_shape_and_the_file_is_created(cfg, all_keys, web, tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    route, calls = _model([_turn("escrever_arquivo", caminho="app.js", conteudo="ok"),
                           {"text": "Criei app.js.", "model": "m", "usage": None, "tool_calls": [], "assistant": {}}])
    monkeypatch.setattr(backends.layer, "chat_route", route)
    httpd, thread = _server(cfg, web)
    try:
        chat = new_chat(project_dir=str(project), mode="edit")
        status, resp, text = call("POST", f"/api/chats/{chat['id']}/messages", {"text": "crie app.js"})
    finally:
        _stop(httpd, thread)
    events = sse(text)
    kinds = [kind for kind, _ in events]
    tool = next(data for kind, data in events if kind == "tool")
    assert status == 200 and tool == {"type": "tool", "name": "Write", "file": str(project.resolve() / "app.js"), "detail": None}
    assert kinds[-1] == "done" and events[-1][1]["text"] == "Criei app.js."
    assert (project / "app.js").read_text(encoding="utf-8") == "ok"
    assert len(calls[0][2]["tools"]) == 9  # as 8 de arquivo/comando + `delegar` (Story 10.4)


@pytest.mark.skipif(not agent_tools.os.name == "nt", reason="PowerShell do Windows")
def test_client_disconnect_is_a_stop_the_command_dies_and_no_more_model_calls(cfg, all_keys, web, tmp_path, monkeypatch):
    import sys
    project = tmp_path / "proj"
    project.mkdir()
    sleeper = f'& "{sys.executable}" -c "import time; time.sleep(120)"'
    route, calls = _model([_turn("executar_comando", comando=sleeper, tempo=120),
                           {"text": "nunca chega", "model": "m", "usage": None, "tool_calls": [], "assistant": {}}])
    monkeypatch.setattr(backends.layer, "chat_route", route)
    httpd, thread = _server(cfg, web)
    try:
        chat = new_chat(project_dir=str(project), mode="edit")
        cid = chat["id"]
        body = json.dumps({"text": "rode o sleeper"}).encode()
        conn = socket.create_connection(("127.0.0.1", PORT), timeout=30)
        conn.sendall((f"POST /api/chats/{cid}/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body)
        received = b""
        while b"200 OK" not in received:
            received += conn.recv(4096)
        deadline = time.monotonic() + 30
        while not procs.running(cid) and time.monotonic() < deadline:
            time.sleep(0.1)
        pids = procs.running(cid)
        assert pids, "o comando não subiu"
        conn.close()                                           # o "Parar" da tela
        deadline = time.monotonic() + 30
        while (procs.running(cid) or procs.is_alive(pids[0])) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert procs.running(cid) == [] and not procs.is_alive(pids[0])
        time.sleep(1)
        assert len(calls) == 1                                   # não chamou o modelo de novo depois do Parar
    finally:
        _stop(httpd, thread)
    assert agent_tools.cancel(cid) is False
