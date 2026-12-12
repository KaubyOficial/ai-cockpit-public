"""Story 10.4 — `delegar`: subagentes do cockpit. Modelos simulados (sem rede), CLI falso (`fake_claude.py`) e o
servidor real para a ponte MCP do Claude Code FCC."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import agent_tools, approval, backends, chain, chats, cli_backends, config as cfgmod, procs, subagents
from cockpit.backends import Unavailable
from test_agent_tools import call, final, new_chat, turn  # noqa: F401
from test_agent_tools import all_keys, cfg, layer_state, proj, real_backends  # noqa: F401
from test_approval import PORT, Screen, api, clean_registry, live, wait_for  # noqa: F401

FAKE = str(Path(__file__).resolve().parent / "fake_claude.py")
MARK = "SUBAGENTE do cockpit"


class Router:
    """`chat_route` simulado: o agente principal e cada subagente têm roteiros próprios (o subagente se reconhece pela
    marca no prompt de sistema). Thread-safe: os subagentes chamam de threads diferentes."""

    def __init__(self, main, sub):
        self.main, self.sub = list(main), sub
        self.lock = threading.Lock()
        self.calls = []

    def __call__(self, provider, messages, **kwargs):
        is_sub = MARK in (kwargs.get("system") or "")
        tools = [t["name"] for t in (kwargs.get("tools") or [])]
        with self.lock:
            self.calls.append({"sub": is_sub, "provider": provider, "tools": tools, "messages": [dict(m) for m in messages],
                               "system": kwargs.get("system"), "model": kwargs.get("model")})
            item = None if is_sub else self.main.pop(0)
        if not is_sub:
            return item
        result = self.sub(provider, messages, kwargs)
        if isinstance(result, BaseException):
            raise result
        return result

    def main_calls(self):
        return [c for c in self.calls if not c["sub"]]

    def sub_calls(self):
        return [c for c in self.calls if c["sub"]]


def install(monkeypatch, main, sub):
    router = Router(main, sub)
    monkeypatch.setattr(backends.layer, "chat_route", router)
    return router


def delegar(*tasks, call_id="d1"):
    return turn(call("delegar", call_id, tarefas=list(tasks)))


def task(title, instruction=None, **extra):
    return {"titulo": title, "instrucao": instruction or f"faça {title}", **extra}


def go(cid, table, config, text="delegue", approver=None):
    return list(chain.run(cid, text, config=config, backends=table, approver=approver))


def cards_of(events):
    """Último retrato de cada cartão `subagent` do stream."""
    last = {}
    for e in events:
        if e["type"] == "subagent":
            last[e["id"]] = e
    return last


def live_threads():
    return [t.name for t in threading.enumerate() if t.name.startswith(("subagent-", "agent-model-call"))]


def tool_result(router, n=1):
    """O texto que o modelo principal recebeu de volta de `delegar` (na n-ésima chamada dele)."""
    return [m for m in router.main_calls()[n]["messages"] if m["role"] == "tool"][-1]["content"]


# ------------------------------------------------------------------ esquema e profundidade

def test_main_agent_has_delegar_and_the_subagent_never_does(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [delegar(task("A")), final("pronto")], lambda p, m, k: final("feito A"))
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    assert events[-1]["type"] == "done"
    main_tools = router.main_calls()[0]["tools"]
    sub_tools = router.sub_calls()[0]["tools"]
    assert main_tools[-1] == "delegar" and len(main_tools) == 9
    assert "delegar" not in sub_tools and len(sub_tools) == 8
    assert agent_tools.DELEGATE_SPEC["parameters"]["required"] == ["tarefas"]
    assert live_threads() == []


def test_subagent_that_insists_on_delegar_gets_an_error_not_a_grandchild(real_backends, cfg, proj, monkeypatch):
    script = [turn(call("delegar", "x1", tarefas=[task("neto")])), final("não deu")]
    seen = []

    def sub(provider, messages, kwargs):
        seen.append([m for m in messages if m["role"] == "tool"])
        return script.pop(0)
    router = install(monkeypatch, [delegar(task("filho")), final("ok")], sub)
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    assert events[-1]["type"] == "done"
    assert "ERRO" in seen[1][0]["content"] and "não está disponível" in seen[1][0]["content"]
    assert len(cards_of(events)) == 1                       # só o filho: nenhum neto nasceu
    assert len(router.sub_calls()) == 2


def test_read_mode_offers_delegar_and_the_subagent_reads_only(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [delegar(task("A")), final("ok")], lambda p, m, k: final("li"))
    go(new_chat(proj, mode="read"), real_backends, cfg)
    assert router.main_calls()[0]["tools"] == ["ler_arquivo", "listar_pasta", "buscar_texto", "delegar"]
    assert router.sub_calls()[0]["tools"] == ["ler_arquivo", "listar_pasta", "buscar_texto"]


def test_backends_without_tools_never_get_delegar(real_backends, cfg, proj):
    session, why = chain._session_for({"project_dir": str(proj)}, real_backends["nvidia"], "edit", "c1", cfg, None,
                                      threading.Event())
    assert session is None and "só conversa" in why
    plain = agent_tools.Session(str(proj), chat_id="c1", mode="edit")
    assert "delegar" not in plain.tool_names()
    assert plain.execute("delegar", {"tarefas": []}).text.startswith("ERRO")


# ------------------------------------------------------------------ paralelo, falha, resultado

def test_two_subagents_run_in_parallel_and_the_results_go_back_to_the_model(real_backends, cfg, proj, monkeypatch):
    spans = {}

    def sub(provider, messages, kwargs):
        instruction = messages[-1]["content"]
        start = time.monotonic()
        time.sleep(0.5)
        spans[instruction] = (start, time.monotonic())
        return final(f"resposta de {instruction}")
    router = install(monkeypatch, [delegar(task("A", "contar A"), task("B", "contar B")), final("Resumo.")], sub)
    cid = new_chat(proj, mode="edit")
    began = time.monotonic()
    events = go(cid, real_backends, cfg)
    took = time.monotonic() - began
    (a0, a1), (b0, b1) = spans["contar A"], spans["contar B"]
    assert max(a0, b0) < min(a1, b1)                        # os dois estavam rodando ao mesmo tempo
    assert took < 0.5 * 2 + 0.4                              # e não um depois do outro
    cards = cards_of(events)
    assert sorted(c["title"] for c in cards.values()) == ["A", "B"]
    assert all(c["state"] == "done" and c["backend"] == "gemini" and c["text"].startswith("resposta de contar")
               for c in cards.values())
    assert all(c["elapsed_ms"] >= 500 for c in cards.values())
    back = tool_result(router)
    assert "resposta de contar A" in back and "resposta de contar B" in back and "gemini" in back
    assert events[-1]["type"] == "done" and events[-1]["text"] == "Resumo."
    saved = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert sorted(e["title"] for e in saved) == ["A", "B"] and all(e["state"] == "done" for e in saved)
    assert chats.load(cid)["messages"][-1]["tools"][-1].startswith("delegou 2 tarefa(s): 2 terminaram")
    assert live_threads() == []


def test_one_failing_subagent_does_not_hide_the_one_that_finished(real_backends, cfg, proj, monkeypatch):
    def sub(provider, messages, kwargs):
        if "quebra" in messages[-1]["content"]:
            return RuntimeError("configuração ruim do provedor")
        return final("tudo certo aqui")
    router = install(monkeypatch, [delegar(task("Bom", "ok"), task("Mau", "quebra tudo")), final("fim")], sub)
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    cards = {c["title"]: c for c in cards_of(events).values()}
    assert cards["Bom"]["state"] == "done" and cards["Mau"]["state"] == "failed"
    assert "configuração ruim" in cards["Mau"]["reason"] and cards["Mau"]["elapsed_ms"] is not None
    back = tool_result(router)
    assert "tudo certo aqui" in back and "configuração ruim" in back and "falhou" in back and "terminou" in back
    assert events[-1]["type"] == "done"


def test_argument_errors_go_back_as_text_and_bad_items_are_refused_one_by_one(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [
        turn(call("delegar", "d1", tarefas=[])), turn(call("delegar", "d2", tarefas=[
            {"titulo": "sem instrução"}, task("X", nivel="genial"), task("Y", backend="nao-existe"), task("Z")])),
        final("fim")], lambda p, m, k: final("z feito"))
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    assert "ERRO" in tool_result(router, 1) and "tarefas" in tool_result(router, 1)
    second = tool_result(router, 2)
    assert "falta 'instrucao'" in second and "nivel 'genial' desconhecido" in second
    assert "backend 'nao-existe' desconhecido" in second and "z feito" in second
    assert [c["title"] for c in cards_of(events).values()] == ["Z"]      # recusada não vira cartão
    assert events[-1]["type"] == "done"


# ------------------------------------------------------------------ tetos 4 / 8

def test_default_limits_queue_beyond_four_and_refuse_beyond_eight(real_backends, cfg, proj, monkeypatch):
    lock = threading.Lock()
    running, peak = [0], [0]

    def sub(provider, messages, kwargs):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        return final("ok " + messages[-1]["content"])
    tasks = [task(f"T{i}", f"t{i}") for i in range(1, 10)]
    router = install(monkeypatch, [delegar(*tasks), final("fim")], sub)
    events = go(new_chat(proj, mode="read"), real_backends, cfg)
    assert peak[0] == 4                                       # 4 ao mesmo tempo, o resto espera
    cards = cards_of(events)
    assert len(cards) == 8 and all(c["state"] == "done" for c in cards.values())
    first_states = {}
    for e in events:
        if e["type"] == "subagent":
            first_states.setdefault(e["id"], e["step"])
    assert sorted(first_states.values()).count("na fila") == 8     # todos aparecem na fila antes de andar
    back = tool_result(router)
    assert "[9] «T9»" in back and "limite de 8 subagentes por mensagem" in back and back.count("terminou") == 8
    assert live_threads() == []


def test_the_limits_come_from_the_agent_config_and_count_the_whole_message(real_backends, cfg, proj, monkeypatch):
    cfg["agent"] = {"subagents_parallel": 1, "subagents_per_message": 3}
    lock = threading.Lock()
    running, peak = [0], [0]

    def sub(provider, messages, kwargs):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return final("ok")
    router = install(monkeypatch, [delegar(task("A"), task("B")), delegar(task("C"), task("D"), call_id="d2"),
                                   final("fim")], sub)
    events = go(new_chat(proj, mode="read"), real_backends, cfg)
    assert peak[0] == 1 and len(cards_of(events)) == 3        # 2 + 1 = 3 por mensagem; o 4º recusado
    assert "limite de 3 subagentes por mensagem" in tool_result(router, 2)
    assert agent_tools.settings({"agent": {"subagents_parallel": 0, "subagents_per_message": "x"}})[
        "subagents_parallel"] == 4


# ------------------------------------------------------------------ Parar

def test_stop_in_the_middle_stops_every_subagent_and_leaves_no_thread(real_backends, cfg, proj, monkeypatch):
    release = threading.Event()
    started = []

    def sub(provider, messages, kwargs):
        started.append(messages[-1]["content"])
        release.wait(15)
        return final("tarde demais")
    install(monkeypatch, [delegar(task("A", "a"), task("B", "b"), task("C", "c")), final("nunca")], sub)
    cid = new_chat(proj, mode="edit")
    events = []
    worker = threading.Thread(target=lambda: events.extend(chain.run(cid, "delegue", config=cfg, backends=real_backends)))
    worker.start()
    try:
        wait_for(lambda: len(started) == 3)
        assert agent_tools.cancel(cid)                          # "Parar"
        worker.join(10)
        assert not worker.is_alive()
    finally:
        release.set()
    cards = cards_of(events)
    assert len(cards) == 3 and all(c["state"] == "stopped" and c["reason"] == "parado" for c in cards.values())
    assert events[-1]["type"] == "error" and "parado" in events[-1]["message"]
    assert "done" not in [e["type"] for e in events]
    saved = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert len(saved) == 3 and all(e["state"] == "stopped" for e in saved)
    wait_for(lambda: live_threads() == [])                      # nada ficou rodando (nem a chamada ao modelo)


def test_stop_while_queued_also_stops_the_ones_that_never_started(real_backends, cfg, proj, monkeypatch):
    cfg["agent"] = {"subagents_parallel": 1}
    release = threading.Event()
    started = []

    def sub(provider, messages, kwargs):
        started.append(1)
        release.wait(15)
        return final("x")
    install(monkeypatch, [delegar(task("A"), task("B"), task("C")), final("nunca")], sub)
    cid = new_chat(proj, mode="read")
    events = []
    worker = threading.Thread(target=lambda: events.extend(chain.run(cid, "delegue", config=cfg, backends=real_backends)))
    worker.start()
    try:
        wait_for(lambda: len(started) == 1)
        agent_tools.cancel(cid)
        worker.join(10)
        assert not worker.is_alive()
    finally:
        release.set()
    assert sorted(c["state"] for c in cards_of(events).values()) == ["stopped"] * 3 and len(started) == 1
    wait_for(lambda: live_threads() == [])


def test_closing_the_stream_early_stops_the_subagents_too(real_backends, cfg, proj, monkeypatch):
    release = threading.Event()
    started = []

    def sub(provider, messages, kwargs):
        started.append(1)
        release.wait(15)
        return final("x")
    install(monkeypatch, [delegar(task("A"), task("B")), final("nunca")], sub)
    stream = chain.run(new_chat(proj, mode="read"), "delegue", config=cfg, backends=real_backends)
    try:
        for event in stream:
            if len(started) == 2 and event["type"] == "subagent":
                break
        stream.close()                                          # o cliente foi embora
    finally:
        release.set()
    wait_for(lambda: live_threads() == [])


# ------------------------------------------------------------------ aprovação com o nome do subagente

def test_subagent_permission_request_names_the_subagent_in_the_approval_card(real_backends, cfg, proj, monkeypatch):
    script = [turn(call("escrever_arquivo", "w1", caminho="saida.txt", conteudo="oi\n")), final("gravei")]
    install(monkeypatch, [delegar(task("Gravar saída", "grave saida.txt")), final("fim")],
            lambda p, m, k: script.pop(0))
    cid = new_chat(proj, mode="ask")
    screen = Screen(cid)
    events = []
    worker = threading.Thread(target=lambda: events.extend(chain.run(cid, "delegue", config=cfg, backends=real_backends)))
    worker.start()
    card = screen.answer_next("allow")
    worker.join(15)
    assert not worker.is_alive()
    assert card["subagent"]["title"] == "Gravar saída" and card["subagent"]["id"].startswith("dlg-")
    assert card["title"] == "subagente «Gravar saída» quer criar/substituir saida.txt"
    assert card["subagent"]["id"] in cards_of(events)       # o mesmo id do cartão do subagente
    assert (proj / "saida.txt").read_text(encoding="utf-8") == "oi\n"
    assert events[-1]["type"] == "done" and cards_of(events)[card["subagent"]["id"]]["state"] == "done"


def test_subagent_permission_denied_goes_back_to_the_subagent_model(real_backends, cfg, proj, monkeypatch):
    seen = []
    script = [turn(call("executar_comando", "c1", comando="echo oi")), lambda: final("o dono negou")]

    def sub(provider, messages, kwargs):
        seen.append([m["content"] for m in messages if m["role"] == "tool"])
        item = script.pop(0)
        return item() if callable(item) else item
    install(monkeypatch, [delegar(task("Rodar")), final("fim")], sub)
    cid = new_chat(proj, mode="ask")
    screen = Screen(cid)
    events = []
    worker = threading.Thread(target=lambda: events.extend(chain.run(cid, "delegue", config=cfg, backends=real_backends)))
    worker.start()
    screen.answer_next("deny")
    worker.join(15)
    assert "o dono negou" in seen[1][0] and events[-1]["type"] == "done"


def test_the_owner_waiting_does_not_eat_the_message_time(real_backends, cfg, proj, monkeypatch):
    clock = agent_tools.MessageClock(10)
    with clock.paused():
        with clock.paused():                                    # duas esperas que se sobrepõem contam uma vez
            frozen = clock.remaining()
            time.sleep(0.3)
            assert abs(clock.remaining() - frozen) < 0.05
    assert clock.remaining() == pytest.approx(frozen, abs=0.1)
    assert agent_tools.MessageClock(10).remaining() <= 10


# ------------------------------------------------------------------ cadeia do subagente: backend, pago, troca

def test_backend_given_goes_first_and_level_defaults_to_the_chat_tier(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [delegar(task("A", backend="groq"), task("B", nivel="simples", backend="gemini")),
                                   final("fim")], lambda p, m, k: final("de " + p))
    cid = new_chat(proj, mode="read", tier="parrudo")
    events = go(cid, real_backends, cfg)
    cards = {c["title"]: c for c in cards_of(events).values()}
    assert cards["A"]["backend"] == "groq" and cards["B"]["backend"] == "gemini"
    models_used = {c["provider"]: c for c in router.sub_calls()}
    assert set(models_used) == {"groq", "gemini"}
    from cockpit import models as models_mod
    assert models_used["groq"]["model"] == models_mod.resolve_tier("groq", "parrudo")["model"]
    assert models_used["gemini"]["model"] == models_mod.resolve_tier("gemini", "simples")["model"]


def test_paid_gate_applies_to_the_subagent_like_to_the_chat(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [delegar(task("A", backend="anthropic")), final("fim")], lambda p, m, k: final("de " + p))
    events = go(new_chat(proj, mode="read"), real_backends, cfg)      # chat pago desligado
    card = list(cards_of(events).values())[0]
    assert card["state"] == "done" and card["backend"] != "anthropic"
    assert "anthropic" not in {c["provider"] for c in router.calls}
    assert any("pago desligado" in s["label"] for s in card["steps"])


def test_a_subagent_falls_to_the_next_backend_like_the_chat_does(real_backends, cfg, proj, monkeypatch):
    def sub(provider, messages, kwargs):
        return Unavailable("chat_http_503") if provider == "gemini" else final("quem respondeu: " + provider)
    router = install(monkeypatch, [delegar(task("A")), final("fim")], sub)
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    card = list(cards_of(events).values())[0]
    assert card["state"] == "done" and card["backend"] == "groq" and card["text"] == "quem respondeu: groq"
    assert any(s["label"].startswith("troquei para groq") for s in card["steps"])
    assert [c["provider"] for c in router.sub_calls()] == ["gemini", "groq"]


def test_a_subagent_on_a_backend_without_tools_answers_text_only_and_says_so(real_backends, cfg, proj, monkeypatch):
    router = install(monkeypatch, [delegar(task("A", backend="nvidia")), final("fim")], lambda p, m, k: final("texto"))
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    card = list(cards_of(events).values())[0]
    assert card["state"] == "done" and card["backend"] == "nvidia"
    assert any(subagents.NO_TOOLS_STEP in s["label"] for s in card["steps"])
    assert router.sub_calls()[0]["tools"] == [] and "NÃO tem ferramentas" in router.sub_calls()[0]["system"]


def test_codex_as_a_subagent_in_ask_mode_fails_at_once_with_the_epic_09_refusal(real_backends, cfg, proj, monkeypatch):
    monkeypatch.setattr(cli_backends.CodexBackend, "executable", lambda self: ["codex-falso"])
    install(monkeypatch, [delegar(task("A", backend="codex")), final("fim")], lambda p, m, k: final("não devia"))
    events = go(new_chat(proj, mode="ask"), real_backends, cfg, approver=lambda *a: "allow")
    card = list(cards_of(events).values())[0]
    assert card["state"] == "failed" and cli_backends.CODEX_NO_ASK[:30] in card["reason"]
    assert events[-1]["type"] == "done"


# ------------------------------------------------------------------ subagente de CLI (CLI falso)

@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(tmp_path / "fstate"))
    (tmp_path / "fstate").mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_PIDS", str(tmp_path / "pids.json"))
    monkeypatch.setattr(cli_backends.ClaudeCodeBackend, "executable", lambda self: [sys.executable, FAKE])

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    yield calls
    procs.kill_all()
    assert procs.running() == []


def test_a_claude_code_subagent_runs_one_cli_call_without_the_native_agent(real_backends, cfg, proj, monkeypatch, fake_cli):
    install(monkeypatch, [delegar(task("CLI", "#tool mexa", backend="claude_code")), final("fim")],
            lambda p, m, k: final("não devia"))
    events = go(new_chat(proj, mode="read"), real_backends, cfg)
    card = list(cards_of(events).values())[0]
    assert card["state"] == "done" and card["backend"] == "claude_code" and card["text"]
    labels = [s["label"] for s in card["steps"]]
    assert any(x.startswith("editando") for x in labels) and any(x.startswith("executando") for x in labels)
    assert all(s["ok"] is True for s in card["steps"])
    argv = fake_cli()[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"       # sem `Agent`: profundidade 1
    assert "mcp__cockpit_delegate__delegar" not in " ".join(argv)    # e sem a ponte do `delegar`


def test_a_cli_subagent_in_edit_mode_disallows_the_native_agent(real_backends, cfg, proj, monkeypatch, fake_cli):
    install(monkeypatch, [delegar(task("CLI", "oi", backend="claude_code")), final("fim")], lambda p, m, k: final("x"))
    events = go(new_chat(proj, mode="edit"), real_backends, cfg)
    argv = fake_cli()[0]["argv"]
    tools = argv[argv.index("--tools") + 1].split(",")
    assert tools == cli_backends.CLI_SUBAGENT_TOOLS.split(",") and "acceptEdits" in argv and "--disallowedTools" not in argv
    assert not {"Agent", "Task", "Workflow", "SendMessage", "ListAgents"} & set(tools) and {"Edit", "Write", "Bash"} <= set(tools)
    ask = cli_backends.ClaudeCodeBackend("claude_code", {"model": "m"}).mode_flags(
        {"mode": "ask", "_no_agent": True, "project_dir": str(proj)})
    assert ask[ask.index("--tools") + 1] == cli_backends.CLI_SUBAGENT_TOOLS and "--permission-prompt-tool" in ask


def test_stop_kills_a_cli_subagent_by_its_own_pid_tree(real_backends, cfg, proj, monkeypatch, fake_cli, tmp_path):
    install(monkeypatch, [delegar(task("CLI", "#hang", backend="claude_code")), final("nunca")], lambda p, m, k: final("x"))
    cid = new_chat(proj, mode="read")
    events = []
    worker = threading.Thread(target=lambda: events.extend(chain.run(cid, "delegue", config=cfg, backends=real_backends)))
    worker.start()
    pids = tmp_path / "pids.json"
    wait_for(lambda: pids.exists() and procs.running())
    own_tags = [t for t in procs._registry if t.startswith(cid + "#dlg-")]
    assert len(own_tags) == 1 and cid not in procs._registry       # tag própria: não é a do chat
    agent_tools.cancel(cid)
    worker.join(15)
    assert not worker.is_alive() and procs.running() == []
    card = list(cards_of(events).values())[0]
    assert card["state"] == "stopped" and events[-1]["type"] == "error"
    wait_for(lambda: live_threads() == [])


def test_a_cli_subagent_permission_card_carries_the_subagent_name_through_the_bridge_token(monkeypatch, proj):
    approval.registry.set_server_url("http://127.0.0.1:1")
    backend = cli_backends.ClaudeCodeBackend("claude_code", {"model": "m"})
    chat = {"id": "c9", "project_dir": str(proj), "mode": "ask", "_subagent": {"id": "dlg-1", "title": "Ler tudo"}}
    setup = backend.approval_setup(chat)
    assert approval.registry.chat_for_token(setup["token"]) == "c9"
    assert approval.registry.token_info(setup["token"])["subagent"] == {"id": "dlg-1", "title": "Ler tudo"}
    plain = backend.approval_setup({"id": "c9", "project_dir": str(proj), "mode": "ask"})
    assert approval.registry.token_info(plain["token"]) == {"subagent": None, "delegator": None}


def test_the_bridge_route_passes_the_subagent_of_the_token_to_the_card(live, proj):
    cid = chats.new_chat("claude_code", "sonnet", project_dir=str(proj), mode="ask")["id"]
    screen = Screen(cid)
    token = approval.registry.issue_token(cid, subagent={"id": "dlg-7", "title": "Ler tudo"})
    from test_approval import bridge_post
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", bridge_post(token, {
        "tool_name": "Bash", "input": {"command": "ls"}, "tool_use_id": "tu1"})))
    thread.start()
    card = wait_for(lambda: screen.cards() and screen.cards()[0])
    assert card["subagent"] == {"id": "dlg-7", "title": "Ler tudo"} and card["title"].startswith("subagente «Ler tudo» quer")
    approval.registry.answer(cid, card["id"], "allow")
    thread.join(10)
    assert out["r"] == (200, {"decision": "allow"})


# ------------------------------------------------------------------ Claude Code FCC: o `delegar` pela ponte MCP

def test_fcc_command_gets_the_delegate_bridge_and_allows_only_that_mcp_tool(proj):
    backend = cli_backends.ClaudeCodeFccBackend("claude_code_fcc", {"model": "x", "base_url": "http://127.0.0.1:8082"})
    delegate = {"url": "http://127.0.0.1:5297", "token": "tok"}
    for mode, flag in (("read", "--tools"), ("edit", "--allowedTools"), ("ask", "--permission-prompt-tool")):
        chat = {"id": "c1", "project_dir": str(proj), "mode": mode, "_delegate": delegate, "cli_session": {}}
        cmd = backend.command(chat, None, {"url": "http://127.0.0.1:5297", "token": "t2"} if mode == "ask" else None)
        configs = [json.loads(cmd[i + 1]) for i, a in enumerate(cmd) if a == "--mcp-config"]
        bridge = [c["mcpServers"]["cockpit_delegate"] for c in configs if "cockpit_delegate" in c["mcpServers"]][0]
        assert bridge["args"] == [str(cli_backends.DELEGATE_BRIDGE_SCRIPT)] and bridge["env"] == {
            "COCKPIT_DELEGATE_URL": delegate["url"], "COCKPIT_DELEGATE_TOKEN": "tok"}
        assert "--strict-mcp-config" in cmd and flag in cmd
        allowed = cmd[cmd.index("--allowedTools") + 1]
        assert "mcp__cockpit_delegate__delegar" in allowed.split(",")
    assert "cockpit_delegate" not in " ".join(backend.command({"id": "c1", "project_dir": str(proj), "mode": "read",
                                                              "cli_session": {}}))
    assert cli_backends.ClaudeCodeBackend.supports_delegate is False and backend.supports_delegate is True


def test_delegate_bridge_script_speaks_mcp_and_runs_the_subagents_through_the_server(live, real_backends, cfg, proj, monkeypatch):
    """Ponte real (processo filho) -> servidor real -> `Delegator` -> subagentes simulados; cartões no stream e no chat."""
    router = install(monkeypatch, [], lambda p, m, k: final("achei 3 linhas em " + m[-1]["content"]))
    cid = chats.new_chat("gemini", "m", project_dir=str(proj), mode="read")["id"]
    screen = Screen(cid)
    delegator = chain._new_delegator(chats.load(cid), cid, "read", cfg, real_backends, None, agent_tools.begin(cid),
                                     agent_tools.MessageClock(60))
    token = approval.registry.issue_token(cid, delegator=delegator)
    env = {"COCKPIT_DELEGATE_URL": f"http://127.0.0.1:{PORT}", "COCKPIT_DELEGATE_TOKEN": token, "SYSTEMROOT": "C:\\Windows"}
    proc = subprocess.Popen([sys.executable, str(cli_backends.DELEGATE_BRIDGE_SCRIPT)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, env=env)

    def rpc(message):
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())
    try:
        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        assert init["result"]["protocolVersion"] == "2025-11-25"
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        assert [t["name"] for t in tools] == ["delegar"] and tools[0]["inputSchema"]["required"] == ["tarefas"]
        reply = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "delegar", "arguments": {
            "tarefas": [task("A", "a.txt"), task("B", "b.txt")]}}})["result"]
        assert "isError" not in reply
        text = reply["content"][0]["text"]
        assert "achei 3 linhas em a.txt" in text and "achei 3 linhas em b.txt" in text and "2 terminaram" in text
        bad = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "delegar", "arguments": {}}})["result"]
        assert bad["isError"] is True and "tarefas" in bad["content"][0]["text"]
        proc.stdin.close()
        proc.wait(10)
    finally:
        proc.kill()
    cards = cards_of(screen.events)
    assert sorted(c["title"] for c in cards.values()) == ["A", "B"] and all(c["state"] == "done" for c in cards.values())
    saved = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert len(saved) == 2 and all(e["state"] == "done" for e in saved)
    assert len(router.sub_calls()) == 2 and live_threads() == []
    # token fora do ar / sem endereço: erro da ferramenta, nada inventado
    from cockpit import delegate_bridge
    for env2 in ({"COCKPIT_DELEGATE_URL": "http://127.0.0.1:9", "COCKPIT_DELEGATE_TOKEN": "t"}, {}):
        monkeypatch.delenv("COCKPIT_DELEGATE_URL", raising=False)
        for key, value in env2.items():
            monkeypatch.setenv(key, value)
        text, failed = delegate_bridge.call_cockpit({"tarefas": [task("A")]})
        assert failed and text.startswith("ERRO")
    approval.registry.end_request(cid)


def test_delegate_route_refuses_unknown_tokens_and_stop_answers_cleanly(live, real_backends, cfg, proj, monkeypatch):
    import urllib.error
    import urllib.request

    def post(token, payload):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/delegate/bridge", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "X-Cockpit-Token": token}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)
    assert post("falso", {"tarefas": [task("A")]})[0] == 403
    cid = chats.new_chat("gemini", "m", project_dir=str(proj), mode="read")["id"]
    plain = approval.registry.issue_token(cid)                      # token de permissão não serve ao delegar
    assert post(plain, {"tarefas": [task("A")]})[0] == 403
    release = threading.Event()
    started = []

    def sub(provider, messages, kwargs):
        started.append(1)
        release.wait(15)
        return final("x")
    install(monkeypatch, [], sub)
    cancel = agent_tools.begin(cid)
    delegator = chain._new_delegator(chats.load(cid), cid, "read", cfg, real_backends, None, cancel, agent_tools.MessageClock(60))
    token = approval.registry.issue_token(cid, delegator=delegator)
    assert post(token, {})[0] == 400
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", post(token, {"tarefas": [task("A"), task("B")]})))
    thread.start()
    try:
        wait_for(lambda: len(started) == 2)
        agent_tools.cancel(cid)                                     # "Parar" também derruba o que a ponte espera
        thread.join(10)
        assert not thread.is_alive()
    finally:
        release.set()
    assert out["r"][0] == 200 and out["r"][1]["ok"] is False and "Parar" in out["r"][1]["text"]
    assert [e["state"] for e in chats.load(cid)["events"] if e["type"] == "subagent"] == ["stopped", "stopped"]
    wait_for(lambda: live_threads() == [])


def test_chain_gives_the_fcc_backend_the_bridge_only_when_the_server_is_up(real_backends, cfg, proj, monkeypatch, fake_cli):
    monkeypatch.setattr(cli_backends.ClaudeCodeFccBackend, "executable", lambda self: [sys.executable, FAKE])
    monkeypatch.setattr(cli_backends.ClaudeCodeFccBackend, "available", lambda self: (True, ""))
    monkeypatch.setattr(cli_backends.fcc, "healthy", lambda *args, **kw: True)   # o proxy "está no ar"
    cfg["order"] = ["claude_code_fcc"]
    cid = new_chat(proj, backend="claude_code_fcc", mode="read")
    go(cid, real_backends, cfg, text="oi")                          # sem servidor: sem ponte
    assert "cockpit_delegate" not in " ".join(fake_cli()[0]["argv"])
    approval.registry.set_server_url("http://127.0.0.1:5297")
    try:
        go(cid, real_backends, cfg, text="oi")
    finally:
        approval.registry.set_server_url(None)
    argv = fake_cli()[1]["argv"]
    config = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["cockpit_delegate"]
    assert config["env"]["COCKPIT_DELEGATE_URL"] == "http://127.0.0.1:5297" and config["env"]["COCKPIT_DELEGATE_TOKEN"]
    system = argv[argv.index("--append-system-prompt") + 1]
    assert "delegar" in system


def test_the_cockpit_delegate_server_in_init_is_not_a_foreign_connector():
    def init(name):
        parser = cli_backends._StreamParser("claude_code_fcc", ".")
        list(parser.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "s", "model": "m",
                                     "mcp_servers": [{"name": name, "status": "connected"}]})))
    init(approval.DELEGATE_SERVER)                                  # a nossa ponte: normal
    init(approval.BRIDGE_SERVER)
    with pytest.raises(RuntimeError, match="conectores MCP"):
        init("conector-do-dono")
