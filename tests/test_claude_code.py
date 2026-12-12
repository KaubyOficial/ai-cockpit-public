"""Story 2.1 — backend Claude Code: testes de unidade com o CLI falso (`fake_claude.py`).

Cobre a linha de comando medida no spike 0.1, o parser do stream-json, a classificação
de limite/erro, a sessão retomada pela cadeia, o ambiente do subprocesso e a morte da
ÁRVORE (fechar o gerador, `kill_tag`, `kill_all`, fechar o servidor, cliente SSE que
some, o próprio Python que morre). A chamada real fica em `test_claude_code_real.py`.
"""
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import backends, chain, chats, cli_backends, procs, server
from cockpit import config as cfgmod
from cockpit.backends import Unavailable

FAKE = str(Path(__file__).resolve().parent / "fake_claude.py")
PORT = 5399


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture(autouse=True)
def no_leftovers():
    """Nenhum teste deixa subprocesso vivo no registro."""
    yield
    procs.kill_all()
    assert procs.running() == []


@pytest.fixture
def world(tmp_path, monkeypatch):
    """(backend com CLI falso, pasta do projeto, função que lê o log de chamadas)."""
    log = tmp_path / "calls.jsonl"
    state = tmp_path / "fake-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    monkeypatch.setenv("FAKE_CLAUDE_PIDS", str(tmp_path / "pids.json"))
    project = tmp_path / "projeto"
    project.mkdir()
    cfg = dict(cfgmod.load_config()["backends"]["claude_code"])
    backend = cli_backends.ClaudeCodeBackend("claude_code", cfg)
    monkeypatch.setattr(backend, "executable", lambda: [sys.executable, FAKE])

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return backend, project, calls


def chat_of(project, **extra):
    chat = {"id": "c1", "project_dir": str(project), "mode": "read", "cli_session": {}}
    chat.update(extra)
    return chat


def drain(backend, chat, text, system=None):
    return list(backend.send(chat, text, system))


def wait_dead(pids, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not any(procs.is_alive(p) for p in pids):
            return True
        time.sleep(0.1)
    return False


def read_pids(path, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            data = json.loads(path.read_text(encoding="utf-8"))
            return [data["child"], data["grandchild"]]
        time.sleep(0.05)
    raise AssertionError("o CLI falso não gravou os PIDs")


# ---------------------------------------------------------------- linha de comando

def test_command_read_mode_is_the_measured_recipe(world):
    backend, project, calls = world
    drain(backend, chat_of(project), "oi")
    call = calls()[0]
    assert call["argv"] == ["-p", "--strict-mcp-config", "--output-format", "stream-json",
                            "--verbose", "--include-partial-messages", "--model", "sonnet",
                            "--tools", "Read,Grep,Glob,Agent"]
    assert call["stdin"] == "oi"  # o prompt vai pelo stdin, nunca depois de flag variádica
    assert Path(call["cwd"]).resolve() == project.resolve()


def test_command_edit_mode_is_the_measured_recipe(world):
    backend, project, calls = world
    drain(backend, chat_of(project, mode="edit"), "oi")
    argv = calls()[0]["argv"]
    assert argv[argv.index("--permission-mode"):] == ["--permission-mode", "acceptEdits",
                                                      "--allowedTools", "Bash"]
    assert "--tools" not in argv


def test_system_goes_to_append_system_prompt(world):
    backend, project, calls = world
    drain(backend, chat_of(project), "oi", system="Seja breve.")
    argv = calls()[0]["argv"]
    assert argv[argv.index("--append-system-prompt") + 1] == "Seja breve."


def test_unknown_mode_is_an_error(world):
    backend, project, _ = world
    with pytest.raises(ValueError, match="modo"):
        drain(backend, chat_of(project, mode="root"), "oi")


# ---------------------------------------------------------------- stream, sessão

def test_events_and_done(world):
    backend, project, _ = world
    events = drain(backend, chat_of(project), "olá mundo")
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "done" and set(kinds[:-1]) == {"delta"}
    done = events[-1]
    assert "".join(e["text"] for e in events[:-1]) == "turno 1: olá mundo" == done["text"]
    assert done["model"] == "claude-fake-1" and done["backend"] == "claude_code"
    assert done["usage"] == {"input_tokens": 42, "output_tokens": 5, "list_cost_usd": 0.001}
    assert set(done["cli_session"]) == {"claude"} and done["cli_session"]["claude"]


def test_second_message_resumes_the_session(world):
    backend, project, calls = world
    first = drain(backend, chat_of(project), "um")[-1]
    session = first["cli_session"]["claude"]
    second = drain(backend, chat_of(project, cli_session=first["cli_session"], mode="edit"), "dois")[-1]
    assert second["text"] == "turno 2: dois" and second["cli_session"]["claude"] == session
    one, two = calls()
    assert "--resume" not in one["argv"]
    assert two["argv"][two["argv"].index("--resume") + 1] == session
    assert "--allowedTools" in two["argv"]  # as flags de modo se repetem na retomada


def test_tool_events_and_separator_between_turns(world):
    backend, project, _ = world
    events = drain(backend, chat_of(project), "#multi")
    assert [e["type"] for e in events if e["type"] != "delta"] == ["tool", "done"]
    tool = next(e for e in events if e["type"] == "tool")
    assert tool["name"] == "Edit" and tool["file"] == "a.txt"
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Vou criar o arquivo.\n\nPronto."


def test_assistant_without_partial_stream_still_shows_text_and_tools(world):
    backend, project, _ = world
    events = drain(backend, chat_of(project), "#tool")
    assert [(e["type"], e.get("name")) for e in events[:2]] == [("tool", "Write"), ("tool", "Bash")]
    assert events[0]["file"] == "criado.txt"
    assert events[1]["detail"] == "echo oi > outro.txt"  # espaços e quebra de linha achatados
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Feito sem streaming."]
    assert events[-1]["text"] == "Feito sem streaming."


def test_non_json_line_is_ignored(world):
    backend, project, _ = world
    assert drain(backend, chat_of(project), "#notjson")[-1]["type"] == "done"


# ---------------------------------------------------------------- falhas

@pytest.mark.parametrize("marker,reason", [
    ("#limit", "quota"),            # frase de limite + is_error + exit 1
    ("#limit0", "quota"),           # frase de limite, exit 0 e sem erro (como a produção trata)
    ("#ratelimit", "quota"),        # rate_limit_event rejected + erro
    ("#crashlimit", "provider_unavailable"),  # sem stdout, 429 no stderr
])
def test_limit_becomes_unavailable(world, marker, reason):
    backend, project, _ = world
    with pytest.raises(Unavailable) as err:
        drain(backend, chat_of(project), f"faça algo {marker}")
    assert str(err.value) == reason


def test_unknown_failure_is_a_plain_error_not_a_switch(world):
    backend, project, _ = world
    with pytest.raises(RuntimeError, match="boom") as err:
        drain(backend, chat_of(project), "#crash")
    assert not isinstance(err.value, Unavailable)


def test_resume_of_missing_session_is_a_plain_error(world):
    backend, project, _ = world
    with pytest.raises(RuntimeError, match="No conversation found"):
        drain(backend, chat_of(project, cli_session={"claude": "nao-existe"}), "oi")


def test_mcp_servers_in_init_refuse_the_session(world):
    backend, project, _ = world
    with pytest.raises(RuntimeError, match="MCP"):
        drain(backend, chat_of(project), "#mcp")


def test_timeout_kills_and_raises_timeout_error(world):
    backend, project, _ = world
    backend.cfg["timeout_seconds"] = 1
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        drain(backend, chat_of(project), "#slow")
    assert time.monotonic() - start < 15 and procs.running() == []


def test_missing_executable_is_unavailable(world, monkeypatch):
    backend, project, _ = world
    monkeypatch.setattr(backend, "executable", lambda: [str(project / "nao-existe.exe")])
    with pytest.raises(Unavailable):
        drain(backend, chat_of(project), "oi")
    monkeypatch.setattr(backend, "executable", lambda: None)
    assert backend.available() == (False, "claude não encontrado no PATH")
    with pytest.raises(Unavailable):
        drain(backend, chat_of(project), "oi")


# ---------------------------------------------------------------- disponibilidade, pasta, ambiente

def test_available_disabled_and_cooldown_shared_with_production(world):
    backend, project, _ = world
    assert backend.available() == (True, "")
    backends.layer.set_cooldown("claude", 600)  # a linha da produção
    ok, reason = backend.available()
    assert not ok and reason.startswith("em pausa até ")
    backend.cfg["enabled"] = False
    assert backend.available() == (False, "desligado")


@pytest.mark.parametrize("folder", [None, "", "  ", "Z:/nao/existe/mesmo"])
def test_project_dir_required_and_must_exist(world, folder):
    backend, project, _ = world
    chat = chat_of(project, project_dir=folder)
    assert backend.usable_for(chat) == (False, "sem pasta de projeto")
    with pytest.raises(ValueError, match="pasta"):
        drain(backend, chat, "oi")


def test_api_keys_never_reach_the_subprocess_and_extra_env_does(world, monkeypatch):
    backend, project, calls = world
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-teste-0123456789")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://nao.deve.chegar")
    monkeypatch.setenv("FAKE_EXTRA", "ambiente-herdado")
    drain(backend, chat_of(project), "oi")
    first = calls()[0]
    assert first["has_api_key"] is False and first["base_url"] is None
    assert first["extra"] == "ambiente-herdado"

    class Fcc(cli_backends.ClaudeCodeBackend):  # o desenho que a Story 2.3 usa
        def extra_env(self):
            return {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8082"}
    fcc = Fcc("claude_code_fcc", dict(backend.cfg))
    fcc.executable = backend.executable
    drain(fcc, chat_of(project), "oi")
    assert calls()[1]["base_url"] == "http://127.0.0.1:8082" and calls()[1]["has_api_key"] is False


def test_status_key_and_probe_use_the_login(world):
    backend, _, _ = world
    assert backend.key_status() == {"configured": True, "source": "assinatura"}
    ok, message = backend.probe()
    # o CLI falso responde "turno 1: Reply with exactly OK.", que NÃO é "OK": o probe reprova
    assert (ok, message) == (False, "FAIL resposta inesperada")


# ---------------------------------------------------------------- cadeia (Story 1.5 + CLI)

class HttpFake(backends.Backend):
    def __init__(self, backend_id, cfg):
        super().__init__(backend_id, cfg)
        self.seen = []

    def available(self):
        return True, ""

    def send(self, chat, text, system=None):
        self.seen.append(backends.history_of(chat, text))
        yield {"type": "delta", "text": "resposta http"}
        yield {"type": "done", "text": "resposta http", "model": "m-http",
               "usage": {"input_tokens": 1, "output_tokens": 1}, "backend": self.id}


@pytest.fixture
def chain_world(world):
    backend, project, calls = world
    cfg = cfgmod.load_config()
    http = HttpFake("gemini", cfg["backends"]["gemini"])
    table = {"claude_code": backend, "gemini": http}
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(project), mode="read")
    return cfg, table, http, chat["id"], calls


def run_chain(chat_id, text, cfg, table):
    return list(chain.run(chat_id, text, config=cfg, backends=table))


def test_chain_stores_session_and_resumes(chain_world):
    cfg, table, _, cid, calls = chain_world
    first = run_chain(cid, "um", cfg, table)
    assert [e["type"] for e in first][-1] == "done" and first[-1]["backend"] == "claude_code"
    session = chats.load(cid)["cli_session"]["claude"]
    second = run_chain(cid, "dois", cfg, table)
    assert second[-1]["text"] == "turno 2: dois"
    assert chats.load(cid)["cli_session"]["claude"] == session
    assert calls()[1]["argv"][calls()[1]["argv"].index("--resume") + 1] == session
    messages = chats.load(cid)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[1]["tokens"] == {"input": 42, "output": 5}


def test_chain_passes_tool_events_through(chain_world):
    cfg, table, _, cid, _ = chain_world
    events = run_chain(cid, "#multi", cfg, table)
    tool = next(e for e in events if e["type"] == "tool")
    assert tool == {"type": "tool", "name": "Edit", "file": "a.txt", "detail": None}


def test_chain_limit_falls_back_and_pauses_the_shared_row(chain_world):
    cfg, table, http, cid, _ = chain_world
    events = run_chain(cid, "#limit", cfg, table)
    kinds = [e["type"] for e in events]
    assert "reset" in kinds and "fallback" in kinds and kinds[-1] == "done"
    fallback = next(e for e in events if e["type"] == "fallback")
    assert (fallback["from"], fallback["to"], fallback["reason"]) == ("claude_code", "gemini", "quota")
    chat = chats.load(cid)
    assert chat["backend"] == "gemini" and chat["cli_session"] == {}
    assert http.seen[0][-1] == {"role": "user", "content": "#limit"}
    assert backends.layer.cooldown_until("claude") is not None
    assert backends.layer.cooldown_until("claude_code") is None


def test_chain_skips_claude_code_without_project_dir(chain_world):
    cfg, table, _, _, _ = chain_world
    chat = chats.new_chat("claude_code", "sonnet")
    chain_list, skipped = chain.chain_for(chat, cfg, table)
    assert ("claude_code", "sem pasta de projeto") in skipped
    assert chain_list[0][0] == "gemini"


def test_chain_paused_claude_row_skips_it(chain_world):
    cfg, table, _, cid, _ = chain_world
    backends.layer.set_cooldown("claude", 600)
    events = run_chain(cid, "oi", cfg, table)
    assert events[0]["type"] == "fallback" and events[0]["from"] == "claude_code"
    assert events[0]["reason"].startswith("em pausa até ")


def test_chain_plain_error_stops_without_switching(chain_world):
    cfg, table, http, cid, _ = chain_world
    events = run_chain(cid, "#crash", cfg, table)
    assert events[-1]["type"] == "error" and "boom" in events[-1]["message"]
    assert http.seen == [] and backends.layer.cooldown_until("claude") is None


# ---------------------------------------------------------------- árvore de processos (NFR8)

def start_hanging(backend, chat):
    """Consome o envio numa thread; devolve (fila de eventos, thread, resultado)."""
    outcome = {}
    first = threading.Event()

    def consume():
        try:
            for event in backend.send(chat, "#hang"):
                first.set()
                outcome.setdefault("events", []).append(event)
        except BaseException as exc:  # noqa: BLE001 - o teste confere o tipo
            outcome["error"] = exc
        finally:
            first.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    assert first.wait(15), "o CLI falso não emitiu o primeiro delta"
    return thread, outcome


def test_closing_the_generator_kills_the_whole_tree(world, tmp_path):
    backend, project, _ = world
    gen = backend.send(chat_of(project), "#hang")
    assert next(gen)["type"] == "delta"
    pids = read_pids(tmp_path / "pids.json")
    assert all(procs.is_alive(p) for p in pids) and procs.running("c1")
    gen.close()
    assert wait_dead(pids), "filho ou neto sobrou depois de fechar o gerador"
    assert procs.running() == []


def test_kill_tag_kills_only_that_chat(world, tmp_path):
    backend, project, _ = world
    thread, outcome = start_hanging(backend, chat_of(project))
    pids = read_pids(tmp_path / "pids.json")
    assert procs.kill_tag("outro-chat") == 0 and all(procs.is_alive(p) for p in pids)
    assert procs.kill_tag("c1") == 1
    assert wait_dead(pids)
    thread.join(10)
    assert isinstance(outcome["error"], RuntimeError)  # terminou sem resultado: erro, não troca
    assert not isinstance(outcome["error"], Unavailable)


def test_kill_all_kills_everything(world, tmp_path):
    backend, project, _ = world
    thread, outcome = start_hanging(backend, chat_of(project))
    pids = read_pids(tmp_path / "pids.json")
    assert procs.kill_all() == 1
    assert wait_dead(pids)
    thread.join(10)
    assert "error" in outcome


def test_server_close_kills_the_running_agent(world, tmp_path):
    backend, project, _ = world
    httpd = server.make_server(PORT + 1, config=cfgmod.load_config(), backends={})
    thread, _ = start_hanging(backend, chat_of(project))
    pids = read_pids(tmp_path / "pids.json")
    httpd.server_close()
    assert wait_dead(pids)
    thread.join(10)


def test_sse_client_disconnect_kills_the_tree_even_without_new_events(world, tmp_path):
    backend, project, _ = world
    cfg = cfgmod.load_config()
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(project))
    httpd = server.make_server(PORT, config=cfg, backends={"claude_code": backend})
    serving = threading.Thread(target=httpd.serve_forever, daemon=True)
    serving.start()
    try:
        body = json.dumps({"text": "#hang"}).encode()
        conn = socket.create_connection(("127.0.0.1", PORT), timeout=15)
        conn.sendall((f"POST /api/chats/{chat['id']}/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                      ).encode() + body)
        received = b""
        while b"event: delta" not in received:  # o agente já está falando e depois trava
            received += conn.recv(4096)
        pids = read_pids(tmp_path / "pids.json")
        assert all(procs.is_alive(p) for p in pids)
        conn.close()  # fechar a aba
        assert wait_dead(pids), "o agente continuou vivo depois que o cliente sumiu"
        deadline = time.monotonic() + 10
        while httpd.is_busy(chat["id"]) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not httpd.is_busy(chat["id"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        serving.join(5)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object é do Windows")
def test_python_dying_takes_the_tree_with_it(world, tmp_path):
    """O Python do cockpit morre sem limpar nada (os._exit): o Job Object leva a árvore."""
    backend, project, _ = world
    script = tmp_path / "dies.py"
    script.write_bytes((
        "import os, sys, time\n"
        f"sys.path.insert(0, {str(Path(procs.__file__).resolve().parent.parent)!r})\n"
        "from cockpit import procs\n"
        f"run = procs.CliRun([sys.executable, {FAKE!r}], input_text='#hang', "
        f"cwd={str(project)!r}, env=dict(os.environ), timeout=60, tag='x')\n"
        "it = run.lines(); next(it)\n"
        "end = time.time() + 20\n"
        "while time.time() < end and not (os.path.exists(os.environ['FAKE_CLAUDE_PIDS']) "
        "and os.path.getsize(os.environ['FAKE_CLAUDE_PIDS'])):\n"
        "    time.sleep(0.05)\n"
        "os._exit(0)\n").encode())
    subprocess.run([sys.executable, str(script)], check=True, timeout=60)
    pids = read_pids(tmp_path / "pids.json")
    assert wait_dead(pids), "o Python morreu e o agente ficou órfão"


def test_is_alive_never_signals_and_reports_exit():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert procs.is_alive(proc.pid)
    finally:
        proc.kill()
        proc.wait()
    assert not procs.is_alive(proc.pid)
