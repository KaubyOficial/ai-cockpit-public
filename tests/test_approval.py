"""Story 9.7 (servidor): "pode editar pedindo" — registro de pedidos, laço HTTP, ponte do Claude Code, Codex."""
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from cockpit import agent_tools, approval, backends, chain, chats, cli_backends, config as cfgmod, logsetup, server
from cockpit.backends import Unavailable
from test_agent_tools import call, final, turn  # noqa: F401  (modelo simulado e helpers do laço)
from test_agent_tools import all_keys, cfg, layer_state, proj  # noqa: F401
from test_server import call as http_call
from test_server import sse

PORT = 5471


@pytest.fixture(autouse=True)
def clean_registry():
    reg = approval.registry
    yield
    for chat_id in list(reg._always) + list(reg._sinks) + [p.chat_id for p in list(reg._pending.values())]:
        reg.close_chat(chat_id)
    reg._tokens.clear()
    reg.server_url = None


def wait_for(predicate, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("esperei e não aconteceu")


class Screen:
    """A tela: recebe os eventos do stream (sink) e responde quando o teste manda."""

    def __init__(self, chat_id):
        self.events = []
        approval.registry.attach(chat_id, self.events.append)
        self.chat_id = chat_id

    def cards(self):
        return [e for e in self.events if e["type"] == "approval"]

    def answer_next(self, answer, n=1):
        card = wait_for(lambda: self.cards()[n - 1] if len(self.cards()) >= n else None)
        approval.registry.answer(self.chat_id, card["id"], answer)
        return card


def ask_in_thread(chat_id, action="write", target="a.txt", cancel=None, **kw):
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("a", approval.registry.ask(
        chat_id, action, target, "detalhe", "diff", cancel=cancel, backend="gemini")))
    thread.start()
    return thread, out


# ------------------------------------------------------------------ registro

def test_ask_blocks_until_the_owner_answers_and_emits_the_card_and_statuses():
    screen = Screen("c1")
    thread, out = ask_in_thread("c1")
    card = wait_for(lambda: screen.cards() and screen.cards()[0])
    assert card["action"] == "write" and card["kind"] == "edit" and card["target"] == "a.txt"
    assert card["detail"] == "detalhe" and card["diff"] == "diff" and card["backend"] == "gemini"
    assert card["title"] == "gemini quer criar/substituir a.txt" and len(card["id"]) == 16
    assert screen.events[1]["phase"] == "aprovacao" and "gemini quer" in screen.events[1]["detail"]
    assert thread.is_alive() and "a" not in out and approval.registry.pending_for("c1")[0]["id"] == card["id"]
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)
    assert out["a"] == "allow" and approval.registry.pending_for("c1") == []
    assert screen.events[-1]["phase"] == "ferramenta"     # a tela sai de "aguardando você"


def test_deny_and_allow_always_per_kind():
    screen = Screen("c1")
    thread, out = ask_in_thread("c1")
    screen.answer_next("deny")
    thread.join(5)
    assert out["a"] == "deny" and approval.registry.always_for("c1") == []
    thread, out = ask_in_thread("c1", "write", "a.txt")
    screen.answer_next("allow_always", 2)
    thread.join(5)
    assert out["a"] == "allow_always" and approval.registry.always_for("c1") == ["edit"]
    before = len(screen.events)
    # a mesma TIPO (edit, mesmo vindo de outra ação) passa sem cartão; outra tipo ainda pergunta
    assert approval.registry.ask("c1", "edit", "b.txt", "x", "", backend="gemini") == "allow"
    assert len(screen.events) == before
    thread, out = ask_in_thread("c1", "command", "")
    screen.answer_next("allow", 3)
    thread.join(5)
    assert out["a"] == "allow" and approval.registry.always_for("c1") == ["edit"]
    # outro chat não herda
    other = Screen("c2")
    thread, out = ask_in_thread("c2")
    other.answer_next("deny")
    thread.join(5)
    assert len(other.cards()) == 1


def test_answer_rules_unknown_other_chat_twice_and_bad_value():
    screen = Screen("c1")
    thread, out = ask_in_thread("c1")
    card = wait_for(lambda: screen.cards() and screen.cards()[0])
    for args, status in ((("c1", card["id"], "talvez"), 400), (("c1", "nao-existe", "allow"), 404),
                         (("outro", card["id"], "allow"), 404), (("c1", None, "allow"), 404)):
        with pytest.raises(approval.ApprovalError) as err:
            approval.registry.answer(*args)
        assert err.value.status == status
    assert thread.is_alive()
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)
    with pytest.raises(approval.ApprovalError) as err:
        approval.registry.answer("c1", card["id"], "deny")
    assert err.value.status == 404            # já saiu do registro


def test_parar_unblocks_and_leaves_no_thread():
    screen = Screen("c1")
    cancel = threading.Event()
    thread, out = ask_in_thread("c1", cancel=cancel)
    wait_for(lambda: screen.cards())
    cancel.set()
    thread.join(5)
    assert not thread.is_alive() and out["a"] == "deny" and approval.registry.pending_for("c1") == []


def test_cancel_chat_end_request_and_close_chat_deny_everything_open():
    for closer in ("cancel_chat", "end_request", "close_chat"):
        screen = Screen("c1")
        threads = [ask_in_thread("c1", target=f"f{i}") for i in range(2)]
        wait_for(lambda: len(screen.cards()) == 2)
        getattr(approval.registry, closer)("c1")
        for thread, out in threads:
            thread.join(5)
            assert not thread.is_alive() and out["a"] == "deny"
        assert approval.registry.pending_for("c1") == []


def test_close_chat_forgets_allow_always_and_tokens_but_end_request_keeps_allow_always():
    screen = Screen("c1")
    thread, out = ask_in_thread("c1")
    screen.answer_next("allow_always")
    thread.join(5)
    token = approval.registry.issue_token("c1")
    approval.registry.end_request("c1")
    assert approval.registry.chat_for_token(token) is None and approval.registry.always_for("c1") == ["edit"]
    approval.registry.close_chat("c1")
    assert approval.registry.always_for("c1") == []


def test_no_screen_means_deny_never_allow():
    assert approval.registry.ask("sem-tela", "write", "a.txt", "x", "") == "deny"


def test_a_dead_client_denies_instead_of_hanging():
    def broken(event):
        raise OSError("cliente foi embora")
    approval.registry.attach("c1", broken)
    assert approval.registry.ask("c1", "command", "", "dir", "") == "deny"
    assert approval.registry.pending_for("c1") == []


def test_allow_always_is_memory_only(tmp_path, monkeypatch):
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(tmp_path / "d"))
    cid = chats.new_chat("gemini", "m", mode="ask")["id"]
    screen = Screen(cid)
    thread, _ = ask_in_thread(cid)
    screen.answer_next("allow_always")
    thread.join(5)
    assert "allow_always" not in json.dumps(chats.load(cid)) and "edit" not in chats.load(cid).get("allow_always", [])


# ------------------------------------------------------------------ pedido do Claude Code -> cartão

def test_describe_claude_tools(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    (root / "a.txt").write_text("um\ndois\n", encoding="utf-8")
    d = approval.describe_claude_tool
    action, target, detail, diff = d("Write", {"file_path": str(root / "a.txt"), "content": "um\nTRES\n"}, str(root))
    assert (action, target) == ("write", "a.txt") and "substituir" in detail and "-dois" in diff and "+TRES" in diff
    action, target, detail, diff = d("Write", {"file_path": str(root / "novo.py"), "content": "print(1)\n"}, str(root))
    assert target == "novo.py" and "criar" in detail and diff == "print(1)\n"
    action, target, detail, diff = d("Edit", {"file_path": str(root / "a.txt"), "old_string": "um", "new_string": "UM"}, str(root))
    assert (action, target) == ("edit", "a.txt") and "-um" in diff and "+UM" in diff
    action, target, detail, diff = d("MultiEdit", {"file_path": str(root / "a.txt"), "edits": [
        {"old_string": "a", "new_string": "b"}, {"old_string": "c", "new_string": "d"}]}, str(root))
    assert action == "edit" and "2 trechos" in detail and diff.count("@@") >= 2
    assert d("Bash", {"command": "npm test"}) == ("command", "", "npm test", "npm test")
    action, target, detail, diff = d("WebFetch", {"url": "https://x"})
    assert (action, target) == ("tool", "WebFetch") and "https://x" in detail
    assert d("NotebookEdit", {"notebook_path": "n.ipynb", "new_source": "x=1"})[0] == "edit"


# ------------------------------------------------------------------ laço HTTP + cadeia

def scripted(monkeypatch, items):
    items = list(items)
    seen = []

    def route(provider, messages, **kwargs):
        seen.append(messages)
        return items.pop(0)
    monkeypatch.setattr(backends.layer, "chat_route", route)
    return seen


def run_ask_chain(cfg, proj, text="crie a.txt", mode="ask", **chat_kw):
    table = backends.load_backends(cfg)
    cid = chats.new_chat("gemini", "m", project_dir=str(proj), mode=mode)["id"]
    return cid, table


def drive(cid, cfg, table, screen_script):
    """Roda a cadeia numa thread, como o servidor; `screen_script(screen)` responde aos cartões."""
    screen = Screen(cid)
    result = {}

    def work():
        result["events"] = [e for e in chain.run(cid, "faça", config=cfg, backends=table)]
    thread = threading.Thread(target=work)
    thread.start()
    screen_script(screen)
    thread.join(20)
    assert not thread.is_alive()
    return screen, result["events"]


def test_http_ask_flow_allow_writes_and_the_card_has_the_diff(cfg, all_keys, proj, monkeypatch):
    (proj / "a.txt").write_text("velho\n", encoding="utf-8")
    scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="novo\n")), final("Feito.")])
    cid, table = run_ask_chain(cfg, proj)
    screen, events = drive(cid, cfg, table, lambda s: s.answer_next("allow"))
    card = screen.cards()[0]
    assert card["action"] == "write" and card["target"] == "a.txt" and "-velho" in card["diff"] and card["backend"] == "gemini"
    assert (proj / "a.txt").read_text(encoding="utf-8") == "novo\n" and events[-1]["type"] == "done"


def test_http_ask_flow_deny_goes_back_to_the_model_and_nothing_is_written(cfg, all_keys, proj, monkeypatch):
    seen = scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="x")),
                                  final("Não fiz: o dono negou.")])
    cid, table = run_ask_chain(cfg, proj)
    screen, events = drive(cid, cfg, table, lambda s: s.answer_next("deny"))
    assert not (proj / "a.txt").exists()
    tool_msg = [m for m in seen[1] if m["role"] == "tool"][0]["content"]
    assert "o dono negou" in tool_msg and events[-1]["type"] == "done"


def test_http_ask_allow_always_asks_once_per_kind_and_reads_never_ask(cfg, all_keys, proj, monkeypatch):
    (proj / "r.txt").write_text("ler", encoding="utf-8")
    scripted(monkeypatch, [
        turn(call("ler_arquivo", "t0", caminho="r.txt")),
        turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="1")),
        turn(call("editar_trecho", "t2", caminho="a.txt", antigo="1", novo="2")),
        turn(call("mover_renomear", "t3", de="a.txt", para="b.txt")),
        final("ok")])
    cid, table = run_ask_chain(cfg, proj)

    def script(screen):
        screen.answer_next("allow_always", 1)      # 1º cartão: escrever -> "editar" liberado sempre
        screen.answer_next("allow", 2)             # 2º cartão: mover (tipo diferente) pergunta de novo
    screen, events = drive(cid, cfg, table, script)
    assert [c["action"] for c in screen.cards()] == ["write", "move"]      # leitura e edit seguinte sem cartão
    assert (proj / "b.txt").read_text(encoding="utf-8") == "2" and events[-1]["type"] == "done"


def test_http_edit_mode_never_asks(cfg, all_keys, proj, monkeypatch):
    scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="x")), final("ok")])
    cid, table = run_ask_chain(cfg, proj, mode="edit")
    screen = Screen(cid)
    events = list(chain.run(cid, "faça", config=cfg, backends=table))
    assert screen.cards() == [] and (proj / "a.txt").exists() and events[-1]["type"] == "done"


def test_http_parar_while_the_card_is_open_ends_parado_without_orphans(cfg, all_keys, proj, monkeypatch):
    scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="x")), final("nunca")])
    cid, table = run_ask_chain(cfg, proj)
    before = threading.active_count()

    def script(screen):
        wait_for(lambda: screen.cards())
        agent_tools.cancel(cid)                      # o que o servidor faz quando o cliente some
        approval.registry.cancel_chat(cid)
    screen, events = drive(cid, cfg, table, script)
    assert events[-1]["type"] == "error" and "parado" in events[-1]["message"]
    assert not (proj / "a.txt").exists() and threading.active_count() <= before
    assert approval.registry.pending_for(cid) == []


def test_http_chat_closed_with_an_open_card_denies_and_finishes(cfg, all_keys, proj, monkeypatch):
    scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="x")), final("Não consegui escrever.")])
    cid, table = run_ask_chain(cfg, proj)

    def script(screen):
        wait_for(lambda: screen.cards())
        approval.registry.close_chat(cid)
    screen, events = drive(cid, cfg, table, script)
    assert not (proj / "a.txt").exists() and approval.registry.pending_for(cid) == []


def test_cli_without_a_screen_refuses_instead_of_allowing(cfg, proj):
    backend = backends.make_backend("claude_code", cfg["backends"]["claude_code"])
    chat = {"id": "c", "project_dir": str(proj), "mode": "ask", "cli_session": {}}
    with pytest.raises(RuntimeError, match="sem tela"):
        list(backend.send(chat, "oi"))


# ------------------------------------------------------------------ Claude Code: flags e Codex

def test_claude_code_ask_command_has_the_prompt_tool_and_the_bridge(cfg, proj):
    backend = backends.make_backend("claude_code", cfg["backends"]["claude_code"])
    chat = {"id": "c", "project_dir": str(proj), "mode": "ask", "cli_session": {}}
    cmd = backend.command(chat, None, {"url": "http://127.0.0.1:5471", "token": "TOK"})
    assert cmd[cmd.index("--permission-mode") + 1] == "default"
    assert cmd[cmd.index("--permission-prompt-tool") + 1] == "mcp__cockpit_approval__approve"
    config = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]["cockpit_approval"]
    assert config["command"] == sys.executable and config["args"][0].endswith("approval_bridge.py")
    assert config["env"] == {"COCKPIT_APPROVAL_URL": "http://127.0.0.1:5471", "COCKPIT_APPROVAL_TOKEN": "TOK"}
    assert "--strict-mcp-config" in cmd and "acceptEdits" not in cmd and "--allowedTools" not in cmd
    edit = backend.command({**chat, "mode": "edit"})
    assert "acceptEdits" in edit and "--permission-prompt-tool" not in edit and "--mcp-config" not in edit
    read = backend.command({**chat, "mode": "read"})
    assert "--tools" in read and "--permission-prompt-tool" not in read


def test_claude_code_ask_uses_a_per_run_token_and_a_long_tool_timeout(cfg, proj, monkeypatch):
    backend = backends.make_backend("claude_code", cfg["backends"]["claude_code"])
    approval.registry.set_server_url("http://127.0.0.1:5471")
    seen = {}

    class FakeRun:
        def __init__(self, cmd, **kw):
            seen["cmd"], seen["env"] = cmd, kw["env"]
            self.returncode, self.stderr = 0, ""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def lines(self):
            return iter(())
    monkeypatch.setattr(cli_backends.procs, "CliRun", FakeRun)
    chat = {"id": "chat-x", "project_dir": str(proj), "mode": "ask", "cli_session": {}}
    with pytest.raises(RuntimeError):         # sem resultado do agente: o parser reclama, o que importa é o que foi montado
        list(backend.send(chat, "oi"))
    token = json.loads(seen["cmd"][seen["cmd"].index("--mcp-config") + 1])["mcpServers"]["cockpit_approval"]["env"]["COCKPIT_APPROVAL_TOKEN"]
    assert approval.registry.chat_for_token(token) == "chat-x" and seen["env"]["MCP_TOOL_TIMEOUT"] == "3600000"


def test_codex_refuses_ask_with_a_clear_message_and_never_runs(cfg, proj):
    backend = backends.make_backend("codex", cfg["backends"]["codex"])
    chat = {"id": "c", "project_dir": str(proj), "mode": "ask", "cli_session": {}}
    with pytest.raises(RuntimeError, match="Codex ainda não pede permissão — escolha só ler ou pode editar sem pedir"):
        backend.command(chat)
    assert backend.command({**chat, "mode": "edit"})        # os outros modos seguem como antes
    assert backend.can_ask is False


def test_chain_ask_mode_only_codex_gives_the_error_and_demotes_it_when_others_exist(cfg, all_keys, proj, monkeypatch):
    table = backends.load_backends(cfg)
    for bid, b in table.items():
        b.cfg["enabled"] = bid in ("codex", "gemini")
    table["codex"].available = lambda: (True, "")
    scripted(monkeypatch, [final("de gemini")])
    cid = chats.new_chat("codex", "gpt", project_dir=str(proj), mode="ask")["id"]
    events = list(chain.run(cid, "oi", config=cfg, backends=table))
    fallback = next(e for e in events if e["type"] == "fallback")
    assert (fallback["from"], fallback["to"], fallback["reason"]) == ("codex", "gemini", chain.REASON_NO_ASK)
    table["gemini"].cfg["enabled"] = False
    cid = chats.new_chat("codex", "gpt", project_dir=str(proj), mode="ask")["id"]
    events = list(chain.run(cid, "oi", config=cfg, backends=table))
    assert events[-1]["type"] == "error" and "Codex ainda não pede permissão" in events[-1]["message"]


# ------------------------------------------------------------------ servidor: POST /approval e ponte

@pytest.fixture
def live(cfg, all_keys, proj, monkeypatch):
    logsetup.setup_logging()
    web = proj.parent / "web"
    web.mkdir()
    httpd = server.make_server(PORT, config=cfg, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def api(method, path, body=None, headers=None):
    status, resp, text = http_call(method, path, body, headers=headers, port=PORT)
    return status, (json.loads(text) if text.strip().startswith(("{", "[")) else text)


def post_message_in_thread(cid, out):
    def work():
        out["status"], _, out["text"] = http_call("POST", f"/api/chats/{cid}/messages", {"text": "crie a.txt"}, port=PORT)
    thread = threading.Thread(target=work)
    thread.start()
    return thread


def test_server_http_flow_card_in_stream_post_answer_and_reload_state(live, proj, monkeypatch):
    scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="oi")), final("Criei.")])
    cid = api("POST", "/api/chats", {"backend": "gemini", "project_dir": str(proj), "mode": "ask"})[1]["id"]
    out = {}
    thread = post_message_in_thread(cid, out)
    pending = wait_for(lambda: api("GET", f"/api/chats/{cid}")[1]["pending_approvals"])    # a tela recarregada vê o cartão
    card = pending[0]
    assert card["action"] == "write" and card["target"] == "a.txt" and card["diff"] == "oi"
    assert api("GET", f"/api/chats/{cid}")[1]["running"] is True
    assert api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "talvez"})[0] == 400
    assert api("POST", f"/api/chats/{cid}/approval", {"id": "nada", "answer": "allow"})[0] == 404
    assert api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "allow", "x": 1})[0] == 400
    status, data = api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "allow_always"})
    assert status == 200 and data == {"ok": True, "answer": "allow_always"}
    assert api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "deny"})[0] == 404
    thread.join(20)
    events = sse(out["text"], status=True)
    kinds = [k for k, _ in events]
    assert kinds.index("approval") < kinds.index("done")
    assert [d["phase"] for k, d in events if k == "status"].count("aprovacao") == 1
    assert (proj / "a.txt").read_text(encoding="utf-8") == "oi"
    state = api("GET", f"/api/chats/{cid}")[1]
    assert state["pending_approvals"] == [] and state["allow_always"] == ["edit"]
    assert api("DELETE", f"/api/chats/{cid}", {})[0] == 200
    assert approval.registry.always_for(cid) == []
    assert api("POST", "/api/chats/nao-existe/approval", {"id": "x", "answer": "allow"})[0] == 404


def test_server_client_disconnect_with_an_open_card_denies_and_frees_the_chat(live, proj, monkeypatch):
    seen = scripted(monkeypatch, [turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="x")), final("nunca")])
    cid = api("POST", "/api/chats", {"backend": "gemini", "project_dir": str(proj), "mode": "ask"})[1]["id"]
    body = json.dumps({"text": "crie"}).encode()
    conn = socket.create_connection(("127.0.0.1", PORT), timeout=20)
    conn.sendall((f"POST /api/chats/{cid}/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
    wait_for(lambda: api("GET", f"/api/chats/{cid}")[1]["pending_approvals"])
    conn.close()                                                           # "Parar"
    wait_for(lambda: not live.is_busy(cid), 15)
    assert not (proj / "a.txt").exists() and api("GET", f"/api/chats/{cid}")[1]["pending_approvals"] == []
    assert len(seen) == 1


def bridge_post(token, payload):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/approval/bridge", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "X-Cockpit-Token": token}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def test_server_bridge_endpoint_waits_for_the_click_and_needs_a_valid_token(live, proj):
    cid = chats.new_chat("claude_code", "sonnet", project_dir=str(proj), mode="ask")["id"]
    screen = Screen(cid)
    token = approval.registry.issue_token(cid)
    assert bridge_post("token-falso", {"tool_name": "Bash", "input": {"command": "x"}})[0] == 403
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", bridge_post(token, {
        "tool_name": "Write", "input": {"file_path": str(proj / "n.py"), "content": "print(1)\n"}, "tool_use_id": "tu1"})))
    thread.start()
    card = wait_for(lambda: screen.cards() and screen.cards()[0])
    assert card["action"] == "write" and card["target"] == "n.py" and card["backend"] == "claude_code"
    assert thread.is_alive()                      # a ponte fica esperando (sem prazo curto)
    assert api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "allow"})[0] == 200
    thread.join(10)
    assert out["r"] == (200, {"decision": "allow"})
    out.clear()
    thread = threading.Thread(target=lambda: out.setdefault("r", bridge_post(token, {"tool_name": "Bash", "input": {"command": "rm -rf x"}})))
    thread.start()
    card = wait_for(lambda: len(screen.cards()) == 2 and screen.cards()[1])
    assert card["action"] == "command" and card["detail"] == "rm -rf x" and card["diff"] == "rm -rf x"
    api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "deny"})
    thread.join(10)
    assert out["r"][0] == 200 and out["r"][1]["decision"] == "deny" and "negou" in out["r"][1]["message"]
    approval.registry.end_request(cid)
    assert bridge_post(token, {"tool_name": "Bash", "input": {}})[0] == 403      # token morre com o pedido


def test_bridge_script_speaks_mcp_and_denies_when_the_cockpit_is_unreachable(live, proj):
    cid = chats.new_chat("claude_code", "sonnet", project_dir=str(proj), mode="ask")["id"]
    screen = Screen(cid)
    token = approval.registry.issue_token(cid)
    env = {"COCKPIT_APPROVAL_URL": f"http://127.0.0.1:{PORT}", "COCKPIT_APPROVAL_TOKEN": token, "SYSTEMROOT": "C:\\Windows"}
    script = str(Path(cli_backends.BRIDGE_SCRIPT))
    proc = subprocess.Popen([sys.executable, script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)

    def rpc(message):
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())
    try:
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        assert init["result"]["protocolVersion"] == "2025-11-25"
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        assert [t["name"] for t in tools] == ["approve"] and "tool_name" in tools[0]["inputSchema"]["required"]
        answer = {}
        reader = threading.Thread(target=lambda: answer.setdefault("r", rpc({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "approve", "arguments": {
                "tool_name": "Write", "input": {"file_path": "a.txt", "content": "ação"}, "tool_use_id": "t"}}})))
        reader.start()
        screen.answer_next("allow")
        reader.join(15)
        decision = json.loads(answer["r"]["result"]["content"][0]["text"])
        assert decision == {"behavior": "allow", "updatedInput": {"file_path": "a.txt", "content": "ação"}}
        proc.stdin.close()
        proc.wait(10)
    finally:
        proc.kill()
    # servidor fora do ar / sem endereço: NEGA
    for env2 in ({"COCKPIT_APPROVAL_URL": "http://127.0.0.1:9", "COCKPIT_APPROVAL_TOKEN": "t"}, {}):
        proc = subprocess.Popen([sys.executable, script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                env={**env2, "SYSTEMROOT": "C:\\Windows"})
        try:
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
                "name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "x"}}}}) + "\n").encode())
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            assert json.loads(reply["result"]["content"][0]["text"])["behavior"] == "deny"
        finally:
            proc.kill()


# ------------------------------------------------------------------ Story 10.3: o cartão diz QUAL subagente pede

def test_bridge_sends_the_tool_use_id_in_the_body_and_the_token_stays_alone(monkeypatch):
    from cockpit import approval_bridge
    seen = []

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return b'{"decision": "allow"}'

    def fake_urlopen(request, timeout=None):
        seen.append((request.get_header("X-cockpit-token"), json.loads(request.data)["tool_use_id"]))
        return Reply()
    monkeypatch.setenv("COCKPIT_APPROVAL_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("COCKPIT_APPROVAL_TOKEN", "tok")
    monkeypatch.setattr(approval_bridge.urllib.request, "urlopen", fake_urlopen)
    args = {"tool_name": "Write", "input": {"file_path": "a"}, "tool_use_id": "toolu_01Sb1qmmw1HPMSsHgbzQdxaY"}
    assert approval_bridge.ask_cockpit(args) == {"behavior": "allow", "updatedInput": {"file_path": "a"}}
    approval_bridge.ask_cockpit({"tool_name": "Bash", "input": {}})
    assert seen == [("tok", "toolu_01Sb1qmmw1HPMSsHgbzQdxaY"), ("tok", None)]


def test_server_bridge_card_names_the_subagent_from_the_stream(live, proj):
    cid = chats.new_chat("claude_code", "sonnet", project_dir=str(proj), mode="ask")["id"]
    screen = Screen(cid)
    token = approval.registry.issue_token(cid)
    approval.registry.note_tool(cid, "toolu_w", {"id": "toolu_a", "title": "Criar c.txt e rodar echo ok"})
    approval.registry.note_tool(cid, "toolu_main", None)
    payload = {"tool_name": "Write", "input": {"file_path": str(proj / "c.txt"), "content": "hello"}}
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", bridge_post(token, {**payload, "tool_use_id": "toolu_w"})))
    thread.start()
    card = wait_for(lambda: screen.cards() and screen.cards()[0])
    assert card["title"] == "subagente «Criar c.txt e rodar echo ok» quer criar/substituir c.txt"
    assert card["subagent"] == {"id": "toolu_a", "title": "Criar c.txt e rodar echo ok"} and card["backend"] == "claude_code"
    assert api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "allow"})[0] == 200
    thread.join(10)
    assert out["r"] == (200, {"decision": "allow"})
    out.clear()
    thread = threading.Thread(target=lambda: out.setdefault("r", bridge_post(token, {**payload, "tool_use_id": "toolu_main"})))
    thread.start()
    card = wait_for(lambda: len(screen.cards()) == 2 and screen.cards()[1])
    assert card["title"].startswith("claude_code quer") and "subagent" not in card
    api("POST", f"/api/chats/{cid}/approval", {"id": card["id"], "answer": "deny"})
    thread.join(10)
    assert out["r"][1]["decision"] == "deny"
    approval.registry.end_request(cid)
