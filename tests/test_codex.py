"""Story 2.2 — backend Codex: testes de unidade com o CLI falso (`fake_codex.py`).

Cobre a linha de comando medida (spike 0.2 e Story 2.2), o parser do `exec --json`, a
classificação de limite/erro, a sessão retomada pela cadeia, o ambiente do subprocesso, a
descoberta do executável e a morte da ÁRVORE. A chamada real fica em `test_codex_real.py`.
"""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import backends, chain, chats, cli_backends, procs
from cockpit import config as cfgmod
from cockpit.backends import Unavailable

FAKE = str(Path(__file__).resolve().parent / "fake_codex.py")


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
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_STATE", str(state))
    monkeypatch.setenv("FAKE_CODEX_PIDS", str(tmp_path / "pids.json"))
    project = tmp_path / "projeto"
    project.mkdir()
    cfg = dict(cfgmod.load_config()["backends"]["codex"])
    backend = cli_backends.CodexBackend("codex", cfg)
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


def flags(argv):
    """Valores de todos os `-c` da linha de comando, em ordem."""
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]


# ---------------------------------------------------------------- linha de comando

def test_registry_and_shipped_config():
    cfg = cfgmod.load_config()["backends"]["codex"]
    assert cfg["kind"] == "cli" and cfg["paid"] is False and cfg["model"]
    assert "codex" not in cfgmod.load_config()["order"]
    assert isinstance(cli_backends.make("codex", cfg), cli_backends.CodexBackend)
    assert cli_backends.CLI_CLASSES["codex"].session_key == "codex"


def test_command_read_mode_is_the_measured_recipe(world):
    backend, project, calls = world
    drain(backend, chat_of(project), "oi")
    call = calls()[0]
    argv = call["argv"]
    assert argv[:2] == ["exec", "--json"] and "resume" not in argv
    assert argv[:4] == ["exec", "--json", "--skip-git-repo-check", "--ignore-user-config"]
    assert 'forced_login_method="chatgpt"' in flags(argv)  # nunca cobra chave de API
    assert 'model_provider="openai"' in flags(argv)
    assert 'sandbox_mode="read-only"' in flags(argv)
    assert not any("workspace-write" in a for a in argv)
    assert argv[-3:-1] == ["-m", backend.model] and argv[-1] == "-"
    assert call["stdin"] == "oi"  # o prompt vai pelo stdin
    assert Path(call["cwd"]).resolve() == project.resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="sandbox do Windows")
def test_windows_sandbox_flag_is_sent_on_windows(world):
    backend, project, calls = world
    drain(backend, chat_of(project), "oi")
    assert 'windows.sandbox="elevated"' in flags(calls()[0]["argv"])
    backend.cfg["windows_sandbox"] = "unelevated"
    drain(backend, chat_of(project), "oi")
    assert 'windows.sandbox="unelevated"' in flags(calls()[1]["argv"])


def test_command_edit_mode_uses_workspace_write(world):
    backend, project, calls = world
    drain(backend, chat_of(project, mode="edit"), "oi")
    argv = calls()[0]["argv"]
    assert 'sandbox_mode="workspace-write"' in flags(argv)
    assert 'sandbox_mode="read-only"' not in flags(argv)


def test_model_and_effort_are_optional(world):
    backend, project, calls = world
    backend.cfg.pop("model")
    backend.cfg["reasoning_effort"] = "medium"
    drain(backend, chat_of(project), "oi")
    argv = calls()[0]["argv"]
    assert "-m" not in argv and 'model_reasoning_effort="medium"' in flags(argv)


def test_cwd_is_the_canonical_path(world):
    """O sandbox do Codex no Windows só reconhece a pasta pelo caminho canônico (sem `..`
    nem nome curto 8.3): medido na Story 2.2, com `ADMINI~1` o `workspace-write` negava."""
    backend, project, calls = world
    (project / "sub").mkdir()
    roundabout = project / "sub" / ".."
    drain(backend, chat_of(project, project_dir=str(roundabout)), "oi")
    assert Path(calls()[0]["cwd"]) == project.resolve()


def test_system_goes_in_developer_instructions_not_in_the_prompt(world):
    """O hook do ai-memory grava o prompt como o dono digitou: as instruções (memória) vão por
    `-c developer_instructions` e o stdin fica só com a mensagem."""
    backend, project, calls = world
    drain(backend, chat_of(project), "oi", system="Seja breve.")
    call = calls()[0]
    assert call["stdin"] == "oi"
    assert "developer_instructions='Seja breve.'" in flags(call["argv"])
    drain(backend, chat_of(project), "oi")
    assert not any(f.startswith("developer_instructions") for f in flags(calls()[1]["argv"]))


def test_instructions_are_one_safe_line_for_the_cmd_shim():
    nasty = "Linha 1" + chr(10) * 2 + 'Linha "2" 100% & |x| <y> ' + chr(39) + "z" + chr(39) + " $HOME ^ " + chr(92) + " .qa04log!"
    flat = cli_backends.one_line_for_argv(nasty)
    assert "\n" not in flat and "\r" not in flat
    assert not set('%^&|<>"!$' + chr(39) + chr(92)) & set(flat)
    assert flat.startswith("Linha 1 ; Linha 2") and ".qa04log" in flat
    assert cli_backends.one_line_for_argv(None) == "" and cli_backends.one_line_for_argv("  ") == ""
    assert len(cli_backends.one_line_for_argv("a " * 5000, cap=100)) <= 100


def test_unknown_mode_is_an_error(world):
    backend, project, _ = world
    with pytest.raises(ValueError, match="modo"):
        drain(backend, chat_of(project, mode="root"), "oi")


# ---------------------------------------------------------------- stream, sessão

def test_events_and_done(world):
    backend, project, _ = world
    events = drain(backend, chat_of(project), "olá mundo")
    kinds = [e["type"] for e in events]
    assert kinds == ["delta", "done"]
    done = events[-1]
    assert events[0]["text"] == "turno 1: olá mundo" == done["text"]
    assert done["model"] == backend.model and done["backend"] == "codex"
    assert done["usage"] == {"input_tokens": 25000, "output_tokens": 5}
    assert set(done["cli_session"]) == {"codex"} and done["cli_session"]["codex"]


def test_second_message_resumes_the_thread_and_repeats_the_mode(world):
    backend, project, calls = world
    first = drain(backend, chat_of(project), "um")[-1]
    thread = first["cli_session"]["codex"]
    second = drain(backend, chat_of(project, cli_session=first["cli_session"], mode="edit"), "dois")[-1]
    assert second["text"] == "turno 2: dois" and second["cli_session"]["codex"] == thread
    one, two = calls()
    assert "resume" not in one["argv"]
    assert two["argv"][:2] == ["exec", "resume"]
    assert two["argv"][-2:] == [thread, "-"]  # opções, depois o id, depois o prompt do stdin
    # o resume NÃO herda o sandbox da sessão (medido): o modo vai de novo, e o da vez vale
    assert 'sandbox_mode="workspace-write"' in flags(two["argv"])
    assert "-s" not in two["argv"] and "--sandbox" not in two["argv"]  # `resume` não aceita


def test_tool_events_and_multiple_messages(world):
    backend, project, _ = world
    events = drain(backend, chat_of(project), "#tool")
    assert [e["type"] for e in events] == ["tool", "tool", "delta", "done"]
    command, change = events[0], events[1]
    assert command["name"] == "command" and command["file"] is None
    assert command["detail"] == "Get-Content -LiteralPath leia.txt"  # sem o embrulho, espaços achatados
    assert (change["name"], change["file"], change["detail"]) == ("file_change", "novo.txt", "add")

    events = drain(backend, chat_of(project), "#multi")
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Vou olhar o arquivo.",
                                                                   "\n\nPronto."]
    assert events[-1]["text"] == "Vou olhar o arquivo.\n\nPronto."


def test_non_json_line_and_warning_error_event_are_ignored(world):
    backend, project, _ = world
    assert drain(backend, chat_of(project), "#notjson")[-1]["type"] == "done"
    assert drain(backend, chat_of(project), "#warn")[-1]["type"] == "done"


# ---------------------------------------------------------------- falhas

@pytest.mark.parametrize("marker,reason", [
    ("#limit", "quota"),            # error + turn.failed com a frase de limite, exit 1
    ("#limit0", "quota"),           # a frase de limite como resposta, exit 0 (como a produção trata)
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


def test_empty_turn_is_a_plain_error(world):
    backend, project, _ = world
    with pytest.raises(RuntimeError, match="em branco") as err:
        drain(backend, chat_of(project), "#empty")
    assert not isinstance(err.value, Unavailable)


def test_resume_of_missing_thread_is_a_plain_error(world):
    backend, project, _ = world
    with pytest.raises(RuntimeError, match="no saved session") as err:
        drain(backend, chat_of(project, cli_session={"codex": "nao-existe"}), "oi")
    assert not isinstance(err.value, Unavailable)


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
    ok, reason = backend.available()
    assert not ok and reason.startswith("codex não encontrado")
    with pytest.raises(Unavailable):
        drain(backend, chat_of(project), "oi")


# ---------------------------------------------------------------- executável (spike 0.2)

def test_executable_uses_the_production_discovery(tmp_path, monkeypatch):
    """`shutil.which("codex")` é None nesta máquina (medido): a descoberta é `runtime.codex_exe()`."""
    backend = cli_backends.CodexBackend("codex", {"kind": "cli"})
    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv("AI_FALLBACK_CODEX_EXE", str(exe))
    assert backend.executable() == [str(exe)]
    monkeypatch.setenv("AI_FALLBACK_CODEX_EXE", str(tmp_path / "nao-existe.exe"))
    assert backend.executable() is None
    assert backend.key_status() == {"configured": False, "source": "assinatura"}


def test_executable_falls_back_to_the_store_copy(tmp_path, monkeypatch):
    app = tmp_path / "OpenAI.Codex_26.1103.7773.0_x64__x" / "app" / "resources"
    old = tmp_path / "OpenAI.Codex_26.1103.4239.0_x64__x" / "app" / "resources"
    for folder in (app, old):
        folder.mkdir(parents=True)
        (folder / "codex.exe").write_bytes(b"")
    monkeypatch.delenv("AI_FALLBACK_CODEX_EXE", raising=False)
    monkeypatch.setattr(cli_backends.runtime.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli_backends.runtime, "WINDOWSAPPS", tmp_path)
    backend = cli_backends.CodexBackend("codex", {"kind": "cli"})
    assert backend.executable() == [str(app / "codex.exe")]  # a maior versão


# ---------------------------------------------------------------- disponibilidade, pasta, ambiente

def test_available_disabled_and_cooldown_shared_with_production(world):
    backend, project, _ = world
    assert backend.available() == (True, "")
    backends.layer.set_cooldown("codex", 600)  # a linha da produção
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


def test_api_keys_never_reach_the_subprocess(world, monkeypatch):
    backend, project, calls = world
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.setenv(name, "valor-que-nao-pode-chegar")
    monkeypatch.setenv("FAKE_EXTRA", "ambiente-herdado")
    drain(backend, chat_of(project), "oi")
    assert calls()[0]["keys"] == [] and calls()[0]["extra"] == "ambiente-herdado"


def test_status_key_and_probe_use_the_login(world):
    backend, _, _ = world
    assert backend.key_status() == {"configured": True, "source": "assinatura"}
    # o CLI falso responde "turno 1: Reply with exactly OK.", que NÃO é "OK": o probe reprova
    assert backend.probe() == (False, "FAIL resposta inesperada")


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
    table = {"codex": backend, "gemini": http}
    chat = chats.new_chat("codex", backend.model, project_dir=str(project), mode="read")
    return cfg, table, http, chat["id"], calls


def run_chain(chat_id, text, cfg, table):
    return list(chain.run(chat_id, text, config=cfg, backends=table))


def test_chain_stores_session_and_resumes(chain_world):
    cfg, table, _, cid, calls = chain_world
    first = run_chain(cid, "um", cfg, table)
    assert first[-1]["type"] == "done" and first[-1]["backend"] == "codex"
    session = chats.load(cid)["cli_session"]["codex"]
    second = run_chain(cid, "dois", cfg, table)
    assert second[-1]["text"] == "turno 2: dois"
    assert chats.load(cid)["cli_session"]["codex"] == session
    assert calls()[1]["argv"][-2] == session
    messages = chats.load(cid)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[1]["tokens"] == {"input": 25000, "output": 5}


def test_chain_passes_tool_events_through(chain_world):
    cfg, table, _, cid, _ = chain_world
    events = run_chain(cid, "#tool", cfg, table)
    tools = [e for e in events if e["type"] == "tool"]
    assert [t["name"] for t in tools] == ["command", "file_change"]


def test_chain_limit_falls_back_and_pauses_the_shared_row(chain_world):
    cfg, table, http, cid, _ = chain_world
    events = run_chain(cid, "#limit", cfg, table)
    kinds = [e["type"] for e in events]
    # sem texto parcial na tela (o limite chega antes de qualquer mensagem) não há "reset"
    assert "fallback" in kinds and "reset" not in kinds and kinds[-1] == "done"
    fallback = next(e for e in events if e["type"] == "fallback")
    assert (fallback["from"], fallback["to"], fallback["reason"]) == ("codex", "gemini", "quota")
    chat = chats.load(cid)
    assert chat["backend"] == "gemini" and chat["cli_session"] == {}
    assert http.seen[0][-1] == {"role": "user", "content": "#limit"}
    assert backends.layer.cooldown_until("codex") is not None
    assert backends.layer.cooldown_until("claude") is None


def test_chain_skips_codex_without_project_dir(chain_world):
    cfg, table, _, _, _ = chain_world
    chat = chats.new_chat("codex", "gpt-5.6-terra")
    chain_list, skipped = chain.chain_for(chat, cfg, table)
    assert ("codex", "sem pasta de projeto") in skipped
    assert chain_list[0][0] == "gemini"


def test_chain_paused_codex_row_skips_it(chain_world):
    cfg, table, _, cid, _ = chain_world
    backends.layer.set_cooldown("codex", 600)
    events = run_chain(cid, "oi", cfg, table)
    assert events[0]["type"] == "fallback" and events[0]["from"] == "codex"
    assert events[0]["reason"].startswith("em pausa até ")


def test_chain_plain_error_stops_without_switching(chain_world):
    cfg, table, http, cid, _ = chain_world
    events = run_chain(cid, "#crash", cfg, table)
    assert events[-1]["type"] == "error" and "boom" in events[-1]["message"]
    assert http.seen == [] and backends.layer.cooldown_until("codex") is None


# ---------------------------------------------------------------- árvore de processos (NFR8)

def read_pids(path, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            data = json.loads(path.read_text(encoding="utf-8"))
            return [data["child"], data["grandchild"]]
        time.sleep(0.05)
    raise AssertionError("o CLI falso não gravou os PIDs")


def wait_dead(pids, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not any(procs.is_alive(p) for p in pids):
            return True
        time.sleep(0.1)
    return False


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
    outcome = {}
    first = threading.Event()

    def consume():
        try:
            for _ in backend.send(chat_of(project), "#hang"):
                first.set()
        except BaseException as exc:  # noqa: BLE001 - o teste confere o tipo
            outcome["error"] = exc
        finally:
            first.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    assert first.wait(15), "o CLI falso não emitiu a primeira mensagem"
    pids = read_pids(tmp_path / "pids.json")
    assert procs.kill_tag("outro-chat") == 0 and all(procs.is_alive(p) for p in pids)
    assert procs.kill_tag("c1") == 1
    assert wait_dead(pids)
    thread.join(10)
    assert isinstance(outcome["error"], RuntimeError)  # terminou sem resultado: erro, não troca
    assert not isinstance(outcome["error"], Unavailable)
