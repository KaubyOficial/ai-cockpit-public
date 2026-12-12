"""Story 9.4 (servidor): evento `status` (fase + início), tempo total e "rodando" na lista de chats."""
import threading
import time

import pytest

from cockpit import agent_tools, backends, chain, chats, config as cfgmod, logsetup, server
from cockpit.backends import Unavailable
from test_server import PORT, all_keys, call, cfg, fakes, jcall, layer_state, web  # noqa: F401


class HttpFake(backends.Backend):
    def __init__(self, backend_id, cfg_):
        super().__init__(backend_id, cfg_)
        self.script = None

    def send(self, chat, text, system=None):
        if isinstance(self.script, BaseException):
            raise self.script
        if callable(self.script):
            self.script(self)
        yield {"type": "delta", "text": "ola "}
        yield {"type": "delta", "text": "mundo"}
        yield {"type": "done", "text": "ola mundo", "model": "m", "usage": None, "backend": self.id}


class CliFake(backends.Backend):
    kind = "cli"
    session_key = "claude"

    def __init__(self, backend_id, cfg_):
        super().__init__(backend_id, {**cfg_, "kind": "cli"})

    def usable_for(self, chat):
        return True, ""

    def available(self):
        return True, ""

    def send(self, chat, text, system=None):
        yield {"type": "tool", "name": "Read", "file": "prd.md", "detail": None}
        yield {"type": "tool", "name": "Edit", "file": "app.js", "detail": None}
        yield {"type": "tool", "name": "Bash", "file": None, "detail": "npm test"}
        yield {"type": "delta", "text": "feito"}
        yield {"type": "done", "text": "feito", "model": "m", "usage": None, "backend": self.id}


@pytest.fixture
def world(cfg, all_keys):
    table = {bid: HttpFake(bid, c) for bid, c in cfg["backends"].items() if c.get("kind", "http") == "http"}
    table["claude_code"] = CliFake("claude_code", cfg["backends"]["claude_code"])
    return table


def go(cid, cfg, table):
    return list(chain.run(cid, "oi", config=cfg, backends=table))


def statuses(events):
    return [(e["phase"], e["detail"]) for e in events if e["type"] == "status"]


def test_http_backend_waits_then_writes_and_done_carries_the_elapsed_time(cfg, world):
    cid = chats.new_chat("gemini", "m")["id"]
    events = go(cid, cfg, world)
    assert [e["type"] for e in events] == ["status", "status", "delta", "delta", "done"]
    assert statuses(events) == [("aguardando", "gemini"), ("escrevendo", "gemini")]  # "escrevendo" só 1 vez
    done = events[-1]
    assert isinstance(done["elapsed_ms"], int) and done["elapsed_ms"] >= 0
    saved = chats.load(cid)["messages"][-1]
    assert saved["elapsed_ms"] == done["elapsed_ms"]


def test_since_is_wall_clock_seconds_and_never_goes_back(cfg, world):
    cid = chats.new_chat("claude_code", "sonnet")["id"]
    before = time.time()
    events = go(cid, cfg, world)
    sinces = [e["since"] for e in events if e["type"] == "status"]
    assert len(sinces) >= 4 and sinces == sorted(sinces) and before - 1 <= sinces[0] <= time.time() + 1


def test_cli_backend_thinks_then_each_tool_step_then_writes(cfg, world):
    cid = chats.new_chat("claude_code", "sonnet")["id"]
    events = go(cid, cfg, world)
    assert statuses(events) == [("pensando", "claude_code"), ("ferramenta", "lendo prd.md"),
                                ("ferramenta", "editando app.js"), ("ferramenta", "executando: npm test"),
                                ("escrevendo", "claude_code")]
    kinds = [e["type"] for e in events]
    # o status do passo vem ANTES do evento `tool` correspondente
    assert kinds[:7] == ["status", "status", "tool", "status", "tool", "status", "tool"]
    assert events[-1]["type"] == "done" and "elapsed_ms" in events[-1]


def test_cli_label_uses_the_path_relative_to_the_project(tmp_path):
    root = tmp_path / "p"
    item = {"name": "Edit", "file": str(root / "src" / "app.js"), "detail": None}
    assert chain.event_label(item, str(root)) == "editando src/app.js"
    assert chain.event_label({"name": "Grep", "file": None, "detail": "TODO"}) == "buscando TODO"
    assert chain.event_label({"name": "file_change", "file": "x/y.py", "detail": "update"}) == "editando y.py"
    assert chain.event_label({"name": "WebFetch"}) == "usando WebFetch"


def test_switch_announces_the_new_backend_with_where_it_came_from(cfg, world):
    world["gemini"].script = Unavailable("chat_http_429")
    cid = chats.new_chat("gemini", "m")["id"]
    events = go(cid, cfg, world)
    kinds = [e["type"] for e in events]
    first = kinds.index("status")
    assert statuses(events)[:2] == [("aguardando", "gemini"), ("aguardando", world and "nvidia")]
    switched = [e for e in events if e["type"] == "status"][1]
    assert switched["from"] == "gemini" and "from" not in events[first]
    assert kinds.index("fallback") < kinds.index("status", first + 1)
    assert events[-1]["backend"] == "nvidia"


def test_stop_ends_with_parado_and_neither_falls_back_nor_pauses(cfg, world):
    cid = chats.new_chat("gemini", "m")["id"]

    def stop(backend):
        agent_tools.cancel(cid)               # o que o servidor faz quando o cliente some
        raise Unavailable("chat_network")     # o agente morto aparece como falha
    world["gemini"].script = stop
    events = go(cid, cfg, world)
    assert [e["type"] for e in events][-2:] == ["status", "error"]
    assert events[-2]["phase"] == "parado" and "parado" in events[-1]["message"]
    assert "fallback" not in [e["type"] for e in events]
    assert backends.layer.cooldown_until("gemini") is None
    assert chats.load(cid)["events"][-1]["reason"] == "parado"


def test_http_tool_loop_announces_each_step_before_running_it(cfg, all_keys, tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "a.txt").write_text("x", encoding="utf-8")
    turns = [
        {"text": "", "model": "m", "usage": None, "assistant": {}, "tool_calls": [
            {"id": "1", "name": "ler_arquivo", "arguments": {"caminho": "a.txt"}}]},
        {"text": "", "model": "m", "usage": None, "assistant": {}, "tool_calls": [
            {"id": "2", "name": "escrever_arquivo", "arguments": {"caminho": "b.txt", "conteudo": "y"}}]},
        {"text": "pronto", "model": "m", "usage": None, "assistant": {}, "tool_calls": []}]
    monkeypatch.setattr(backends.layer, "chat_route", lambda *a, **k: turns.pop(0))
    table = backends.load_backends(cfg)
    cid = chats.new_chat("gemini", "m", project_dir=str(project), mode="edit")["id"]
    events = go(cid, cfg, table)
    assert statuses(events) == [("aguardando", "gemini"), ("ferramenta", "lendo a.txt"), ("aguardando", "gemini"),
                                ("ferramenta", "editando b.txt"), ("aguardando", "gemini"), ("escrevendo", "gemini")]
    kinds = [e["type"] for e in events]
    assert kinds.index("status", 1) < kinds.index("tool")          # anuncia antes de executar
    assert [e["name"] for e in events if e["type"] == "tool"] == ["Read", "Write"]
    assert events[-1]["type"] == "done"


def test_step_label_texts():
    assert agent_tools.step_label("executar_comando", {"comando": "npm test"}) == "executando: npm test"
    assert agent_tools.step_label("ler_arquivo", {}) == "lendo um arquivo"
    assert agent_tools.step_label("mover_renomear", {"de": "a", "para": "b"}) == "movendo a"
    assert agent_tools.step_label("apagar", {"caminho": "x"}) == "apagando x"
    assert agent_tools.step_label("buscar_texto", {"texto": "TODO"}) == "buscando TODO"


def test_message_elapsed_is_validated():
    cid = chats.new_chat("gemini", "m")["id"]
    for bad in (-1, True, "3", 1.5):
        with pytest.raises(ValueError):
            chats.append_message(cid, "assistant", "x", backend="gemini", model="m", elapsed_ms=bad)
    assert "elapsed_ms" not in chats.append_message(cid, "assistant", "x", backend="gemini", model="m")["messages"][-1]


def test_chat_list_and_get_say_who_is_running(cfg, fakes, web):
    logsetup.setup_logging()
    gate = threading.Event()
    fakes["gemini"].gate = gate
    httpd = server.make_server(PORT, config=cfg, backends=fakes, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        busy = jcall("POST", "/api/chats", {"backend": "gemini"})[1]["id"]
        idle = jcall("POST", "/api/chats", {"backend": "gemini"})[1]["id"]
        rows = {r["id"]: r for r in jcall("GET", "/api/chats")[1]["chats"]}
        assert rows[busy]["running"] is False and rows[busy]["running_since"] is None
        sender = threading.Thread(target=lambda: call("POST", f"/api/chats/{busy}/messages", {"text": "oi"}))
        sender.start()
        assert fakes["gemini"].first_sent.wait(10)
        rows = {r["id"]: r for r in jcall("GET", "/api/chats")[1]["chats"]}
        assert rows[busy]["running"] is True and abs(rows[busy]["running_since"] - time.time()) < 30
        assert rows[idle]["running"] is False
        got = jcall("GET", f"/api/chats/{busy}")[1]
        assert got["running"] is True and got["running_since"] == rows[busy]["running_since"]
        gate.set()
        sender.join(10)
        deadline = time.monotonic() + 5
        while httpd.is_busy(busy) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert jcall("GET", f"/api/chats/{busy}")[1]["running"] is False
    finally:
        gate.set()
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)
