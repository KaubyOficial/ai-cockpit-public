import http.client
import json
import shutil
import socket
import threading
import time

import pytest

from cockpit import backends, chats, logsetup, paths, server
from cockpit import config as cfgmod
from cockpit.__main__ import main
from cockpit.backends import Unavailable

PORT = 5397
BUSY_PORT = 5398


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def cfg():
    return cfgmod.load_config()


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, c in cfgmod.load_config()["backends"].items():
        if "key_file" not in c:
            continue  # backend de CLI: login de assinatura, sem arquivo de chave
        (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())
    return secrets


class Fake(backends.Backend):
    """Backend real (available/enabled/paid) com `send` roteirizado e sem rede."""

    def __init__(self, backend_id, cfg_):
        super().__init__(backend_id, cfg_)
        self.script = None      # None = "ok de <id>"; exceção = levanta; texto = responde isso
        self.gate = None        # Event: o `done` só sai depois dele
        self.first_sent = threading.Event()
        self.calls = []

    def send(self, chat, text, system=None):
        self.calls.append(backends.history_of(chat, text))
        if isinstance(self.script, BaseException):
            raise self.script
        answer = self.script if self.script is not None else f"ok de {self.id} #{len(self.calls)}"
        yield {"type": "delta", "text": answer}
        self.first_sent.set()
        if self.gate is not None:
            self.gate.wait(10)
        yield {"type": "done", "text": answer, "model": f"m-{self.id}",
               "usage": {"input_tokens": 7, "output_tokens": 2}, "backend": self.id}


@pytest.fixture
def fakes(cfg, all_keys):
    return {bid: Fake(bid, c) for bid, c in cfg["backends"].items()}


@pytest.fixture
def web(tmp_path):
    folder = tmp_path / "web"
    folder.mkdir()
    return folder


@pytest.fixture
def srv(cfg, fakes, web):
    logsetup.setup_logging()
    httpd = server.make_server(PORT, config=cfg, backends=fakes, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


# ---------------------------------------------------------------- cliente

def call(method, path, body=None, headers=None, raw=None, host=None, port=PORT):
    """(status, headers, texto). `body` vira JSON com Content-Type certo; `raw` vai cru."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.putrequest(method, path, skip_host=host is not None)
        if host is not None:
            conn.putheader("Host", host)
        data = raw
        send = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            send.setdefault("Content-Type", "application/json")
        if data is not None:
            send["Content-Length"] = str(len(data))
        for name, value in send.items():
            conn.putheader(name, value)
        conn.endheaders(data)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8")
        return resp.status, resp, text
    finally:
        conn.close()


def jcall(method, path, body=None, **kw):
    status, resp, text = call(method, path, body, **kw)
    return status, json.loads(text)


def sse(text, status=False):
    """Eventos do SSE; o `status` (Story 9.4) só vem com status=True (testes em test_status_events.py)."""
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = block.split("\n")
        assert lines[0].startswith("event: ") and lines[1].startswith("data: "), block
        events.append((lines[0][7:], json.loads(lines[1][6:])))
    return events if status else [e for e in events if e[0] != "status"]


def new_chat(backend="gemini", **extra):
    status, chat = jcall("POST", "/api/chats", {"backend": backend, **extra})
    assert status == 201, chat
    return chat


def say(chat_id, text="oi"):
    status, resp, body = call("POST", f"/api/chats/{chat_id}/messages", {"text": text})
    return status, resp, body


# ---------------------------------------------------------------- conversa

def test_two_messages_by_sse_whole_and_in_order(srv):
    chat = new_chat()
    assert chat["backend"] == "gemini" and chat["model"] == "gemini-3.6-flash"
    for n in (1, 2):
        status, resp, body = say(chat["id"], f"mensagem {n}")
        assert status == 200
        assert resp.getheader("Content-Type") == "text/event-stream; charset=utf-8"
        assert resp.getheader("Cache-Control") == "no-cache"
        events = sse(body)
        assert [k for k, _ in events] == ["delta", "done"]
        assert events[0][1] == {"type": "delta", "text": f"ok de gemini #{n}"}
        assert events[1][1]["text"] == f"ok de gemini #{n}"
        assert events[1][1]["switched"] is False
    status, got = jcall("GET", f"/api/chats/{chat['id']}")
    assert status == 200
    assert [(m["role"], m["content"]) for m in got["messages"]] == [
        ("user", "mensagem 1"), ("assistant", "ok de gemini #1"),
        ("user", "mensagem 2"), ("assistant", "ok de gemini #2")]
    # o 2º pedido levou o histórico do 1º
    assert [m["content"] for m in srv._backends["gemini"].calls[1]] == [
        "mensagem 1", "ok de gemini #1", "mensagem 2"]
    status, listing = jcall("GET", "/api/chats")
    assert [c["id"] for c in listing["chats"]] == [chat["id"]]
    assert listing["chats"][0]["n_messages"] == 4


def test_forced_switch_sends_fallback_before_done(srv, fakes):
    fakes["gemini"].script = Unavailable("quota")
    chat = new_chat()
    status, _, body = say(chat["id"])
    kinds = [k for k, _ in sse(body)]
    assert status == 200 and kinds == ["fallback", "delta", "done"]
    fb = sse(body)[0][1]
    assert fb["from"] == "gemini" and fb["to"] == "nvidia"
    assert sse(body)[2][1]["switched"] is True


def test_reset_event_is_forwarded(srv, fakes):
    # backend que mostra parcial e cai: a cadeia emite `reset`; o SSE repassa
    class Partial(Fake):
        def send(self, chat, text, system=None):
            yield {"type": "delta", "text": "meio"}
            raise Unavailable("quota")
    srv._backends["gemini"] = Partial("gemini", fakes["gemini"].cfg)
    chat = new_chat()
    _, _, body = say(chat["id"])
    assert [k for k, _ in sse(body)] == ["delta", "reset", "fallback", "delta", "done"]


def test_error_event_when_chain_exhausted(srv, fakes):
    for fake in fakes.values():
        fake.script = Unavailable("quota")
    chat = new_chat()
    status, _, body = say(chat["id"], "x")
    events = sse(body)
    assert status == 200 and events[-1][0] == "error"
    assert "indisponíveis" in events[-1][1]["message"]


def test_empty_message_is_400_before_stream(srv):
    chat = new_chat()
    for payload in ({"text": ""}, {"text": "   "}, {}, {"text": 5}):
        status, data = jcall("POST", f"/api/chats/{chat['id']}/messages", payload)
        assert status == 400 and "vazia" in data["error"]
    status, data = jcall("POST", f"/api/chats/{chat['id']}/messages", {"text": "a", "x": 1})
    assert status == 400


def test_message_to_missing_chat_is_404(srv):
    status, data = jcall("POST", "/api/chats/nao-existe/messages", {"text": "oi"})
    assert status == 404 and "não existe" in data["error"]


def test_second_post_in_same_chat_is_409(srv, fakes):
    gate = threading.Event()
    fakes["gemini"].gate = gate
    chat = new_chat()
    result = {}

    def first():
        result["first"] = say(chat["id"], "devagar")

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert fakes["gemini"].first_sent.wait(10)
        status, data = jcall("POST", f"/api/chats/{chat['id']}/messages", {"text": "outra"})
        assert status == 409 and data["error"] == "chat ocupado"
        status, data = jcall("DELETE", f"/api/chats/{chat['id']}", {})
        assert status == 409
    finally:
        gate.set()
        thread.join(10)
    assert [k for k, _ in sse(result["first"][2])] == ["delta", "done"]
    assert len(jcall("GET", f"/api/chats/{chat['id']}")[1]["messages"]) == 2
    # liberado: o chat volta a aceitar
    assert say(chat["id"], "agora sim")[0] == 200


def test_client_closing_mid_stream_does_not_kill_server(srv, fakes):
    gate = threading.Event()
    fakes["gemini"].gate = gate
    chat = new_chat()
    payload = json.dumps({"text": "oi"}).encode("utf-8")
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    sock.sendall((f"POST /api/chats/{chat['id']}/messages HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n"
                  f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
                  ).encode() + payload)
    assert fakes["gemini"].first_sent.wait(10)
    sock.close()
    gate.set()
    # o servidor segue de pé e o chat é liberado
    deadline = time.time() + 10
    while srv.is_busy(chat["id"]) and time.time() < deadline:
        time.sleep(0.05)
    assert not srv.is_busy(chat["id"])
    assert jcall("GET", "/api/backends")[0] == 200
    assert say(chat["id"], "de novo")[0] == 200


# ---------------------------------------------------------------- segurança

@pytest.mark.parametrize("host", ["evil.com", "evil.com:5397", "127.0.0.1.evil.com",
                                  "localhost:1234", "127.0.0.1:abc", "[::1]:5397", "0.0.0.0:5397"])
def test_foreign_host_is_refused(srv, host):
    status, resp, text = call("GET", "/api/backends", host=host)
    assert status == 421 and "Host" in json.loads(text)["error"]


@pytest.mark.parametrize("host", [f"127.0.0.1:{PORT}", "127.0.0.1", f"localhost:{PORT}",
                                  "LOCALHOST", f"Localhost:{PORT}"])
def test_local_host_is_accepted(srv, host):
    assert call("GET", "/api/backends", host=host)[0] == 200


def test_missing_host_is_refused(srv):
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    sock.sendall(b"GET /api/backends HTTP/1.0\r\n\r\n")
    data = b""
    while chunk := sock.recv(4096):
        data += chunk
    sock.close()
    assert data.startswith(b"HTTP/1.0 421")


def test_foreign_origin_on_post_is_403_and_nothing_happens(srv):
    for origin in ("http://evil.com", "null", f"http://127.0.0.1.evil.com:{PORT}",
                   f"https://127.0.0.1:{PORT}", "http://127.0.0.1:9999"):
        status, data = jcall("POST", "/api/chats", {"backend": "gemini"},
                             headers={"Origin": origin})
        assert status == 403, origin
    assert jcall("GET", "/api/chats")[1]["chats"] == []


@pytest.mark.parametrize("origin", [f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"])
def test_own_origin_is_accepted(srv, origin):
    status, _ = jcall("POST", "/api/chats", {"backend": "gemini"}, headers={"Origin": origin})
    assert status == 201


def test_no_cors_headers_anywhere(srv):
    chat = new_chat()
    for method, path, body in (("GET", "/api/backends", None), ("GET", "/", None),
                               ("GET", f"/api/chats/{chat['id']}", None),
                               ("GET", "/api/nada", None), ("POST", "/api/chats", {})):
        _, resp, _ = call(method, path, body, headers={"Origin": f"http://localhost:{PORT}"})
        assert not [h for h, _ in resp.getheaders() if h.lower().startswith("access-control")]
    status, resp, _ = call("OPTIONS", "/api/chats", headers={"Origin": "http://evil.com",
                                                             "Access-Control-Request-Method": "POST"})
    assert status == 501 and resp.getheader("Access-Control-Allow-Origin") is None


@pytest.mark.parametrize("ctype", [None, "text/plain", "application/x-www-form-urlencoded",
                                   "multipart/form-data; boundary=x"])
def test_state_change_without_json_content_type_is_refused(srv, ctype):
    headers = {"Content-Type": ctype} if ctype else {}
    for method, path in (("POST", "/api/chats"), ("PATCH", "/api/chats/abc"),
                         ("PUT", "/api/config"), ("DELETE", "/api/chats/abc")):
        status, resp, text = call(method, path, raw=b'{"backend": "gemini"}', headers=headers)
        assert status == 415, (method, ctype)
    assert jcall("GET", "/api/chats")[1]["chats"] == []


def test_json_content_type_with_charset_is_accepted(srv):
    status, _ = jcall("POST", "/api/chats", {"backend": "gemini"},
                      headers={"Content-Type": "application/json; charset=utf-8"})
    assert status == 201


def test_body_limits_and_bad_json(srv):
    status, data = jcall("POST", "/api/chats", raw=b"{not json",
                         headers={"Content-Type": "application/json"})
    assert status == 400 and data["error"] == "JSON inválido"
    status, data = jcall("POST", "/api/chats", raw=b"[1]",
                         headers={"Content-Type": "application/json"})
    assert status == 400
    status, data = jcall("POST", "/api/chats", raw=b"\xff\xfe",
                         headers={"Content-Type": "application/json"})
    assert status == 400
    # 1 MB + 1 declarado: recusa antes de ler
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    sock.sendall((f"POST /api/chats HTTP/1.0\r\nHost: 127.0.0.1:{PORT}\r\n"
                  f"Content-Type: application/json\r\nContent-Length: {server.MAX_BODY + 1}\r\n\r\n"
                  ).encode())
    data = b""
    while chunk := sock.recv(4096):
        data += chunk
    sock.close()
    assert data.startswith(b"HTTP/1.0 413")
    # no limite exato passa do tamanho (mas é JSON inválido)
    big = b'{"backend":"gemini","project_dir":"' + b"x" * 1000 + b'"}'
    assert jcall("POST", "/api/chats", raw=big, headers={"Content-Type": "application/json"})[0] == 201
    # sem Content-Length
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    sock.sendall((f"POST /api/chats HTTP/1.0\r\nHost: 127.0.0.1:{PORT}\r\n"
                  "Content-Type: application/json\r\n\r\n").encode())
    data = b""
    while chunk := sock.recv(4096):
        data += chunk
    sock.close()
    assert data.startswith(b"HTTP/1.0 411")


def test_errors_are_json_without_traceback_and_mask_keys(srv, fakes):
    for path in ("/api/nada", "/api/chats/../../etc"):
        status, resp, text = call("GET", path)
        assert status == 404 and json.loads(text).keys() == {"error"}
        assert "Traceback" not in text and resp.getheader("Content-Type").startswith("application/json")
    status, resp, text = call("DELETE", "/api/backends", {})
    assert status == 405 and resp.getheader("Allow") == "GET"
    # o texto de um erro do backend com a chave nunca sai
    secret = "secret-gemini-0123456789"
    backends.keys.read_key("gemini", fakes["gemini"].cfg["key_file"])
    fakes["gemini"].script = RuntimeError(f"falha com {secret} no meio")
    chat = new_chat()
    status, _, body = say(chat["id"])
    assert "falha com" in body and secret not in body
    assert secret not in jcall("GET", f"/api/chats/{chat['id']}")[1]["events"][0]["reason"]


def test_access_log_has_method_path_status_and_no_body(srv):
    chat = new_chat()
    say(chat["id"], "texto-secreto-da-conversa")
    jcall("GET", "/api/backends?x=1")
    log_text = (paths.logs_dir() / "cockpit.log").read_text(encoding="utf-8")
    assert f"POST /api/chats/{chat['id']}/messages 200" in log_text
    assert "GET /api/backends 200" in log_text and "x=1" not in log_text
    assert "texto-secreto-da-conversa" not in log_text


# ---------------------------------------------------------------- porta

def test_second_server_on_same_port_is_refused(srv):
    with pytest.raises(server.PortBusy, match=f"porta {PORT} ocupada; feche o outro cockpit"):
        server.make_server(PORT)
    assert jcall("GET", "/api/chats")[0] == 200  # o primeiro segue servindo


def test_busy_port_held_by_other_process_is_refused_not_skipped():
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", BUSY_PORT))
    blocker.listen()
    try:
        with pytest.raises(server.PortBusy, match=f"porta {BUSY_PORT} ocupada"):
            server.make_server(BUSY_PORT)
    finally:
        blocker.close()


def test_serve_command_fails_with_message_when_port_busy(capsys):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", BUSY_PORT))
    blocker.listen()
    try:
        code = main(["serve", "--port", str(BUSY_PORT)])
    finally:
        blocker.close()
    err = capsys.readouterr().err
    assert code != 0 and f"porta {BUSY_PORT} ocupada; feche o outro cockpit" in err


def test_server_binds_only_loopback(srv):
    assert srv.server_address[0] == "127.0.0.1"


# ---------------------------------------------------------------- chats

def test_create_chat_validation(srv):
    status, data = jcall("POST", "/api/chats", {"backend": "nao-existe"})
    assert status == 400 and "desconhecido" in data["error"]
    assert jcall("POST", "/api/chats", {})[0] == 400
    assert jcall("POST", "/api/chats", {"backend": "gemini", "bogus": 1})[0] == 400
    assert jcall("POST", "/api/chats", {"backend": "gemini", "mode": "x"})[0] == 400
    assert jcall("POST", "/api/chats", {"backend": "gemini", "pane": 9})[0] == 400
    chat = new_chat("groq", model="outro-modelo", pane=2, mode="edit", paid=True, project_dir="C:/x")
    assert (chat["model"], chat["pane"], chat["mode"], chat["paid"]) == ("outro-modelo", 2, "edit", True)


def test_get_chat_errors(srv):
    assert jcall("GET", "/api/chats/nao-existe")[0] == 404
    assert jcall("GET", "/api/chats/a%20b")[0] == 400
    paths.chats_dir().mkdir(parents=True, exist_ok=True)
    (paths.chats_dir() / "quebrado.json").write_bytes(b"{")
    status, data = jcall("GET", "/api/chats/quebrado")
    assert status == 500 and "corrompido" in data["error"]


def test_patch_chat(srv):
    chat = new_chat()
    cid = chat["id"]
    status, got = jcall("PATCH", f"/api/chats/{cid}", {"backend": "groq", "paid": True,
                                                       "title": "Meu chat", "mode": "edit",
                                                       "pane": 3, "project_dir": "D:/p",
                                                       "model": "m-novo"})
    assert status == 200
    assert (got["backend"], got["paid"], got["title"], got["mode"], got["pane"],
            got["project_dir"], got["model"]) == ("groq", True, "Meu chat", "edit", 3, "D:/p", "m-novo")
    assert jcall("GET", f"/api/chats/{cid}")[1]["backend"] == "groq"
    for bad in ({"bogus": 1}, {"messages": []}, {"id": "x"}, {}, {"backend": "nope"},
                {"mode": "x"}, {"paid": "sim"}, {"title": "  "}):
        status, data = jcall("PATCH", f"/api/chats/{cid}", bad)
        assert status == 400, bad
    assert jcall("GET", f"/api/chats/{cid}")[1]["backend"] == "groq"
    assert jcall("PATCH", "/api/chats/nao-existe", {"paid": True})[0] == 404


def test_delete_chat(srv):
    cid = new_chat()["id"]
    assert jcall("DELETE", f"/api/chats/{cid}", {}) == (200, {"deleted": cid})
    assert jcall("GET", f"/api/chats/{cid}")[0] == 404
    assert jcall("DELETE", f"/api/chats/{cid}", {})[0] == 404


# ---------------------------------------------------------------- backends / config

def test_backends_status_never_contains_a_key(cfg, all_keys, web):
    httpd = server.make_server(PORT, config=cfg, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, resp, text = call("GET", "/api/backends")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)
    data = json.loads(text)
    assert status == 200 and sorted(data) == sorted(cfg["backends"])
    assert "secret-" not in text and "0123456789" not in text
    gem = data["gemini"]
    assert gem["key"] == {"configured": True, "source": "file"} and gem["available"] == [True, ""]
    assert gem["paid"] is False and gem["model"] == "gemini-3.6-flash"


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    folder = tmp_path / "cfg"
    folder.mkdir()
    shutil.copy(paths.project_root() / "config" / "backends.json", folder / "backends.json")
    monkeypatch.setenv("COCKPIT_CONFIG_DIR", str(folder))
    return folder


@pytest.fixture
def real_srv(cfg_dir, all_keys, web):
    """Servidor sem injeção: lê a config do disco, como em produção."""
    logsetup.setup_logging()
    httpd = server.make_server(PORT, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def test_get_config_is_the_effective_merge(real_srv, cfg_dir):
    assert jcall("GET", "/api/config")[1] == cfgmod.load_config(cfg_dir)
    (cfg_dir / "local.json").write_bytes(json.dumps({"backends": {"groq": {"enabled": False}}}).encode())
    assert jcall("GET", "/api/config")[1]["backends"]["groq"]["enabled"] is False


def test_put_config_writes_only_local_json(real_srv, cfg_dir):
    base_before = (cfg_dir / "backends.json").read_bytes()
    status, data = jcall("PUT", "/api/config", {
        "order": ["groq", "gemini", "nvidia", "openrouter", "anthropic", "api"],
        "backends": {"gemini": {"enabled": False, "daily_requests": 5, "model": "gemini-x"},
                     "groq": {"paid": False}}})
    assert status == 200
    assert data["order"][0] == "groq" and data["backends"]["gemini"]["enabled"] is False
    assert data["backends"]["gemini"]["base_url"].startswith("https://generativelanguage")  # mesclado
    assert (cfg_dir / "backends.json").read_bytes() == base_before
    local = json.loads((cfg_dir / "local.json").read_bytes().decode("utf-8"))
    assert local == {"order": ["groq", "gemini", "nvidia", "openrouter", "anthropic", "api"],
                     "backends": {"gemini": {"enabled": False, "daily_requests": 5, "model": "gemini-x"},
                                  "groq": {"paid": False}}}
    assert sorted(p.name for p in cfg_dir.iterdir()) == ["backends.json", "local.json"]  # sem sobra
    assert jcall("GET", "/api/config")[1] == data
    # 2ª chamada mescla com o que já estava no local.json
    status, data2 = jcall("PUT", "/api/config", {"backends": {"gemini": {"enabled": True}}})
    assert status == 200
    local = json.loads((cfg_dir / "local.json").read_bytes().decode("utf-8"))
    assert local["backends"]["gemini"] == {"enabled": True, "daily_requests": 5, "model": "gemini-x"}
    assert local["order"][0] == "groq"
    assert data2["backends"]["gemini"]["enabled"] is True


@pytest.mark.parametrize("body", [
    {"backends": {"gemini": {"key_file": "~/.secrets/outra.key"}}},
    {"backends": {"gemini": {"base_url": "https://evil.example/v1"}}},
    {"backends": {"gemini": {"kind": "cli"}}},
    {"backends": {"gemini": {"max_request_tokens": 10}}},
    {"backends": {"gemini": {"enabled": "sim"}}},
    {"backends": {"gemini": {"daily_tokens": -1}}},
    {"backends": {"gemini": {"daily_tokens": True}}},
    {"backends": {"gemini": {"model": "  "}}},
    {"backends": {"fantasma": {"enabled": True}}},
    {"backends": {"gemini": "x"}},
    {"backends": []},
    {"order": ["gemini", "fantasma"]},
    {"order": "gemini"},
    {"order": [1]},
    {"other": 1},
    {},
])
def test_put_config_rejects_and_writes_nothing(real_srv, cfg_dir, body):
    base_before = (cfg_dir / "backends.json").read_bytes()
    status, data = jcall("PUT", "/api/config", body)
    assert status == 400 and "error" in data
    assert not (cfg_dir / "local.json").exists()
    assert (cfg_dir / "backends.json").read_bytes() == base_before
    assert sorted(p.name for p in cfg_dir.iterdir()) == ["backends.json"]


def test_put_config_with_bad_existing_local_is_500_and_untouched(real_srv, cfg_dir):
    (cfg_dir / "local.json").write_bytes(b"{quebrado")
    status, data = jcall("PUT", "/api/config", {"order": ["gemini"]})
    assert status == 500 and "ilegível" in data["error"]
    assert (cfg_dir / "local.json").read_bytes() == b"{quebrado"


def test_put_config_applies_to_next_request(real_srv, cfg_dir):
    jcall("PUT", "/api/config", {"backends": {"gemini": {"enabled": False}}})
    status, data = jcall("GET", "/api/backends")
    assert data["gemini"]["enabled"] is False and data["gemini"]["available"] == [False, "desligado"]


# ---------------------------------------------------------------- tela

def test_root_without_index_is_text_page(srv):
    status, resp, text = call("GET", "/")
    assert status == 200 and resp.getheader("Content-Type") == "text/plain; charset=utf-8"
    assert text.startswith("AI Cockpit \u2014 a tela chega no \u00c9pico 05; use /api/")


def test_static_files_from_web_dir(srv, web):
    (web / "index.html").write_bytes("<h1>Olá</h1>".encode("utf-8"))
    (web / "app.js").write_bytes(b"console.log(1)")
    (web / "sub").mkdir()
    (web / "sub" / "x.css").write_bytes(b"a{}")
    status, resp, text = call("GET", "/")
    assert status == 200 and text == "<h1>Olá</h1>"
    assert resp.getheader("Content-Type") == "text/html; charset=utf-8"
    assert call("GET", "/app.js")[2] == "console.log(1)"
    assert call("GET", "/sub/x.css")[1].getheader("Content-Type").startswith("text/css")
    assert call("GET", "/nao-tem.js")[0] == 404
    assert call("GET", "/sub")[0] == 404  # pasta não lista
    assert call("POST", "/app.js", {})[0] == 404


@pytest.mark.parametrize("path", ["/../secret.txt", "/%2e%2e/secret.txt", "/sub/../../secret.txt",
                                  "/..%5csecret.txt", "/%2e%2e%5csecret.txt", "/C:/Windows/win.ini",
                                  "/%00", "//secret.txt"])
def test_static_never_escapes_web_dir(srv, web, path):
    (web.parent / "secret.txt").write_bytes(b"segredo")
    (web / "sub").mkdir()
    status, resp, text = call("GET", path)
    assert status == 404 and "segredo" not in text


# ---------------------------------------------------------------- /api/status (Story 3.3)

def test_api_status_lists_every_backend_without_keys(srv, cfg, monkeypatch):
    from cockpit import quota_codex
    monkeypatch.setattr(quota_codex, "read", lambda **kw: {
        "id": "codex", "state": "ok", "source": "medido", "read_at": 1.0, "windows": []})
    secret = "secret-gemini-0123456789"
    backends.keys.read_key("gemini", cfg["backends"]["gemini"]["key_file"])
    status, resp, text = call("GET", "/api/status")
    assert status == 200 and resp.getheader("Content-Type").startswith("application/json")
    body = json.loads(text)
    assert set(body) == {"backends", "read_at", "mcp_backends", "mcp_warning"} and isinstance(body["read_at"], float)
    expected = list(cfg["order"]) + [b for b in cfg["backends"] if b not in cfg["order"]]
    assert [e["id"] for e in body["backends"]] == expected
    assert secret not in text
    assert {e["id"]: e for e in body["backends"]}["anthropic"]["state"] == "paid_off"
    paid = jcall("GET", "/api/status?paid=1")[1]
    assert {e["id"]: e for e in paid["backends"]}["anthropic"]["state"] != "paid_off"
    assert call("POST", "/api/status", {})[0] == 405


# ---------------------------------------------------------------- teto de chats (5.1) e salvar config (5.3)

def test_get_config_always_has_max_open_chats_default_5(real_srv, cfg_dir):
    assert jcall("GET", "/api/config")[1]["max_open_chats"] == 5
    (cfg_dir / "local.json").write_bytes(json.dumps({"max_open_chats": 4}).encode())
    assert jcall("GET", "/api/config")[1]["max_open_chats"] == 4


def test_get_config_adds_max_open_chats_to_injected_config(srv, cfg):
    srv._config = {k: v for k, v in cfg.items() if k != "max_open_chats"}
    assert jcall("GET", "/api/config")[1]["max_open_chats"] == 5


def test_put_config_max_open_chats_valid_goes_only_to_local_json(real_srv, cfg_dir):
    base_before = (cfg_dir / "backends.json").read_bytes()
    status, data = jcall("PUT", "/api/config", {"max_open_chats": 8})
    assert status == 200 and data["max_open_chats"] == 8
    assert json.loads((cfg_dir / "local.json").read_bytes().decode("utf-8")) == {"max_open_chats": 8}
    assert (cfg_dir / "backends.json").read_bytes() == base_before
    status, data = jcall("PUT", "/api/config", {"max_open_chats": 1, "order": ["groq", "gemini"]})
    assert status == 200 and data["max_open_chats"] == 1 and data["order"] == ["groq", "gemini"]
    assert jcall("PUT", "/api/config", {"max_open_chats": 20})[0] == 200


@pytest.mark.parametrize("value", [0, 21, True, False, "5", 2.5, None, [5]])
def test_put_config_max_open_chats_invalid_is_400_and_writes_nothing(real_srv, cfg_dir, value):
    status, data = jcall("PUT", "/api/config", {"max_open_chats": value})
    assert status == 400 and "max_open_chats" in data["error"]
    assert not (cfg_dir / "local.json").exists()


def test_update_local_config_saves_order_enabled_and_daily_tokens(cfg_dir):
    base_before = (cfg_dir / "backends.json").read_bytes()
    order = ["groq", "gemini", "nvidia", "openrouter", "anthropic", "api"]
    effective = server.update_local_config(cfg_dir, {
        "order": order, "max_open_chats": 6,
        "backends": {"gemini": {"enabled": False, "daily_tokens": 123456},
                     "groq": {"daily_tokens": 0}}})
    assert effective["order"] == order and effective["max_open_chats"] == 6
    assert effective["backends"]["gemini"]["enabled"] is False
    assert effective["backends"]["gemini"]["daily_tokens"] == 123456
    local = json.loads((cfg_dir / "local.json").read_bytes().decode("utf-8"))
    assert local == {"order": order, "max_open_chats": 6,
                     "backends": {"gemini": {"enabled": False, "daily_tokens": 123456},
                                  "groq": {"daily_tokens": 0}}}
    assert (cfg_dir / "backends.json").read_bytes() == base_before
    assert cfgmod.load_config(cfg_dir) == effective
    with pytest.raises(ValueError, match="daily_tokens"):
        server.update_local_config(cfg_dir, {"backends": {"gemini": {"daily_tokens": -5}}})
    with pytest.raises(ValueError, match="campo não editável: outro"):
        server.update_local_config(cfg_dir, {"outro": 1})
    assert json.loads((cfg_dir / "local.json").read_bytes().decode("utf-8")) == local


# ---------------------------------------------------------------- arquivos (5.4)

def _raw_status(body_len, method="PUT", path="/api/files"):
    """Só declara o Content-Length (sem enviar o corpo) e devolve a linha de status."""
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    try:
        sock.sendall((f"{method} {path} HTTP/1.0\r\nHost: 127.0.0.1:{PORT}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {body_len}\r\n\r\n").encode())
        data = b""
        while chunk := sock.recv(4096):
            data += chunk
    finally:
        sock.close()
    return data.split(b"\r\n", 1)[0].decode()


def _files_get(root, rel=""):
    from urllib.parse import quote
    return jcall("GET", f"/api/files?root={quote(str(root), safe='')}&path={quote(rel, safe='')}")


def test_http_files_list_read_save_roundtrip(srv, tmp_path):
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "a.txt").write_bytes(b"um\r\ndois\r\n")
    status, listing = _files_get(proj)
    assert status == 200 and listing["type"] == "dir"
    assert [e["name"] for e in listing["entries"]] == ["a.txt"]
    status, doc = _files_get(proj, "a.txt")
    assert status == 200 and doc["content"] == "um\r\ndois\r\n" and doc["readonly"] is False
    status, saved = jcall("PUT", "/api/files", {
        "root": str(proj), "path": "a.txt", "content": "novo\r\n",
        "expected_mtime": doc["mtime"], "expected_size": doc["size"]})
    assert status == 200 and saved["size"] == 6 and saved["path"] == "a.txt"
    assert (proj / "a.txt").read_bytes() == b"novo\r\n"
    # o mesmo baseline agora está velho: 409 com o estado do disco; force passa
    status, data = jcall("PUT", "/api/files", {
        "root": str(proj), "path": "a.txt", "content": "outro",
        "expected_mtime": doc["mtime"], "expected_size": doc["size"]})
    assert status == 409 and data["conflict"] is True and data["size"] == 6
    assert data["error"] == "o arquivo mudou no disco desde que abriu"
    assert (proj / "a.txt").read_bytes() == b"novo\r\n"
    status, _ = jcall("PUT", "/api/files", {
        "root": str(proj), "path": "a.txt", "content": "outro", "force": True,
        "expected_mtime": doc["mtime"], "expected_size": doc["size"]})
    assert status == 200 and (proj / "a.txt").read_bytes() == b"outro"


def test_http_files_errors(srv, tmp_path, home):
    proj = tmp_path / "proj"
    proj.mkdir()
    assert _files_get(proj, "nao.txt")[0] == 404
    assert _files_get(proj, "..\\x")[0] == 400
    assert jcall("GET", "/api/files")[0] == 400  # sem root
    assert _files_get("C:\\")[0] == 400
    assert _files_get(home / ".secrets")[0] == 400  # a pasta já existe (all_keys)
    status, data = _files_get(home, ".secrets")
    assert status == 403 and data["error"] == "fora da pasta do projeto"
    big = "a" * (2 * 1024 * 1024 + 1)
    assert jcall("PUT", "/api/files", {"root": str(proj), "path": "x", "content": big})[0] == 413
    assert jcall("DELETE", "/api/files", {})[0] == 405
    assert call("PUT", "/api/files", raw=b"{}", headers={"Content-Type": "text/plain"})[0] == 415


def test_body_limit_is_6mb_only_on_put_files(srv):
    assert _raw_status(server.MAX_FILE_BODY + 1).startswith("HTTP/1.0 413")
    assert _raw_status(server.MAX_BODY + 1, "PUT", "/api/config").startswith("HTTP/1.0 413")
    assert _raw_status(server.MAX_BODY + 1, "POST", "/api/open-in-editor").startswith("HTTP/1.0 413")
    assert _raw_status(server.MAX_BODY + 1, "POST", "/api/chats").startswith("HTTP/1.0 413")
    assert server.MAX_BODY == 1024 * 1024 and server.MAX_FILE_BODY == 6 * 1024 * 1024


def test_files_put_body_between_1mb_and_6mb_is_read(srv, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    content = '"' * (750 * 1024)  # aspas escapadas: o JSON passa de 1 MB
    status, data = jcall("PUT", "/api/files", {"root": str(proj), "path": "q.txt", "content": content})
    assert status == 200, data
    assert (proj / "q.txt").read_bytes() == content.encode("utf-8")
    # o mesmo corpo em PUT /api/config continua recusado (1 MB)
    status, _ = jcall("PUT", "/api/config", {"order": ["gemini"], "x": content})
    assert status == 413


def test_http_open_in_editor_with_fake_launcher(srv, tmp_path, monkeypatch):
    from cockpit import files
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_bytes(b"x")
    calls = []
    monkeypatch.setattr(files, "launch", lambda args, use_cmd=False: calls.append((list(args), use_cmd)))
    monkeypatch.setattr(files, "find_editor", lambda: ("cursor", "C:\\c\\Cursor.exe"))
    status, data = jcall("POST", "/api/open-in-editor", {"root": str(proj)})
    assert status == 200 and data["opened"] is True and data["editor"] == "cursor"
    assert data["target"] == str(proj.resolve())
    monkeypatch.setattr(files, "find_editor", lambda: ("code", "C:\\c\\code.exe"))
    status, data = jcall("POST", "/api/open-in-editor", {"root": str(proj), "path": "a.py"})
    assert status == 200 and data["editor"] == "code" and data["target"].endswith("a.py")
    monkeypatch.setattr(files, "find_editor", lambda: None)
    status, data = jcall("POST", "/api/open-in-editor", {"root": str(proj)})
    assert status == 404 and data["error"] == "Cursor/VS Code não encontrado"
    danger = tmp_path / "a&b"
    danger.mkdir()
    monkeypatch.setattr(files, "find_editor", lambda: ("code", "C:\\c\\code.cmd"))
    assert jcall("POST", "/api/open-in-editor", {"root": str(danger)})[0] == 400
    assert jcall("POST", "/api/open-in-editor", {"root": str(proj), "path": "..\\x"})[0] == 400
    assert len(calls) == 2
