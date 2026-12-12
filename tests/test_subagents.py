"""Story 10.3 — subagentes do Claude Code: o stream vira cartões `subagent`.

Reproduz, linha a linha, os streams REAIS gravados (`tests/fixtures`,
`tests/fixtures/claude_subagents_*.jsonl`; o campo `_t` é do gravador e é descartado aqui). Cobre o agrupamento
(`cli_backends._Subagents`), o que NÃO pode vazar para a resposta principal, o segundo plano (2 `result`), os
estados medidos e os não medidos (falha/parada/aninhado: sintéticos), a gravação no chat e o nome do subagente
no cartão de aprovação.
"""
import json
import threading
import time
from pathlib import Path

import pytest

from cockpit import approval, backends as backends_mod, chain, chats, cli_backends
from test_claude_code import FAKE, chain_world, layer_state, no_leftovers, world  # noqa: F401

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PARALLEL_A, PARALLEL_B = "toolu_01Ec52xLxmc9S7TeALdftnsn", "toolu_01JFJ4HtRLUXkE1EjdujKgxP"
BACKGROUND_ID = "toolu_01C1PkJCtKSjTkCWa1e3jpC2"
ASK_ID, ASK_WRITE_ID = "toolu_01B4QC7jgMZxa94rBtH9Smx2", "toolu_01Sb1qmmw1HPMSsHgbzQdxaY"


class FakeRegistry:
    """Só o que o parser usa da ponte de permissão: anota quem usa cada ferramenta."""

    def __init__(self):
        self.notes = {}

    def note_tool(self, chat_id, tool_use_id, subagent=None):
        self.notes[(chat_id, tool_use_id)] = subagent


def fixture_lines(name):
    lines = []
    for raw in (FIXTURES / f"claude_subagents_{name}.jsonl").read_text(encoding="utf-8").splitlines():
        if raw.strip():
            record = json.loads(raw)
            record.pop("_t", None)
            lines.append(record)
    return lines


def replay(name, registry=None, chat_id="chat1"):
    """(eventos emitidos, parser) depois de alimentar o parser com o stream gravado."""
    parser = cli_backends._StreamParser("claude_code", "pasta", chat_id=chat_id)
    if registry is not None:
        parser.subagents.registry = registry
    events = []
    for record in fixture_lines(name):
        events += list(parser.feed(json.dumps(record)))
    events += list(parser.close_cards())
    return events, parser


def cards_of(events):
    """Último retrato de cada cartão, na ordem em que nasceram."""
    last = {}
    for event in events:
        if event["type"] == "subagent":
            last[event["id"]] = event
    return last


def history_of(events, card_id):
    return [e for e in events if e["type"] == "subagent" and e["id"] == card_id]


def feed_all(parser, records):
    out = []
    for record in records:
        out += list(parser.feed(json.dumps(record)))
    return out


def new_parser(**kw):
    parser = cli_backends._StreamParser("claude_code", "pasta", chat_id="chat1", **kw)
    parser.subagents.registry = FakeRegistry()
    return parser


def agent_call(card_id="toolu_a", description="Ler arquivos", name="Agent", **extra):
    return {"type": "assistant", "parent_tool_use_id": None, "message": {"id": "m1", "model": "claude-haiku-5-5", "content": [
        {"type": "tool_use", "id": card_id, "name": name,
         "input": {"description": description, "prompt": "faça", "subagent_type": "general-purpose", **extra}}]}}


def started(card_id="toolu_a", task_id="task1", **extra):
    return {"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": card_id,
            "description": "Ler arquivos", "is_backgrounded": False, **extra}


def notification(card_id="toolu_a", status="completed", summary="feito", task_id="task1", ms=1234):
    return {"type": "system", "subtype": "task_notification", "task_id": task_id, "tool_use_id": card_id,
            "status": status, "summary": summary, "usage": {"duration_ms": ms}}


# ---------------------------------------------------------------- stream gravado: 2 subagentes em paralelo (editar)

def test_parallel_stream_makes_two_cards_with_the_subagent_model_and_final_text():
    events, parser = replay("edit_parallel")
    cards = cards_of(events)
    assert list(cards) == [PARALLEL_A, PARALLEL_B]
    a, b = cards[PARALLEL_A], cards[PARALLEL_B]
    assert (a["title"], b["title"]) == ("Contar linhas de a.txt", "Contar linhas de b.txt")
    for card in (a, b):
        assert card["type"] == "subagent" and card["parent"] is None and card["backend"] == "claude_code"
        assert card["state"] == "done" and card["model"] == "claude-sonnet-5-5"   # o do subagente, não o do chat
        assert card["steps"] and card["text"] and card["since"] > 0
        assert "Subagent hand-back" not in card["text"] and "tools-used-before-summary" not in card["text"]
    assert b["elapsed_ms"] == 8772                                  # task_notification.usage.duration_ms (spike)
    assert b["text"].startswith("b.txt tem 2 linhas")
    assert a["text"].startswith("O arquivo `")
    assert parser.model == "claude-haiku-5-5"                       # o modelo do chat continua o do agente principal


def test_parallel_cards_run_at_the_same_time_and_every_snapshot_is_complete():
    events, _ = replay("edit_parallel")
    running = set()
    peak = 0
    for event in events:
        if event["type"] != "subagent":
            continue
        (running.add if event["state"] == "running" else running.discard)(event["id"])
        peak = max(peak, len(running))
        assert {"id", "parent", "title", "backend", "model", "state", "step", "since", "steps"} <= set(event)
        assert event["state"] in ("running", "done", "failed", "stopped")
    assert peak == 2 and not running
    first = history_of(events, PARALLEL_A)[0]
    assert first["state"] == "running" and first["steps"] == []     # nasce quando o `Agent` é chamado


def test_current_step_comes_from_task_progress_and_denied_tool_is_marked():
    events, _ = replay("edit_parallel")
    steps = [e["step"] for e in history_of(events, PARALLEL_A)]
    assert any(s.startswith("Running") or s.startswith("Bash") for s in steps)
    final = cards_of(events)[PARALLEL_A]
    marks = [(s["label"].split(" ")[0], s["ok"]) for s in final["steps"]]
    assert ("PowerShell", False) in marks and ("Bash", True) in marks      # permission_denied e tool_result ok


def test_subagent_messages_never_leak_into_the_main_answer():
    events, parser = replay("edit_parallel")
    streamed = "".join(e["text"] for e in events if e["type"] == "delta")
    assert streamed.strip() == parser.result["result"].strip()
    subagent_text = " ".join(c["text"] for c in cards_of(events).values())
    assert subagent_text and subagent_text not in streamed
    # as ferramentas dos subagentes (PowerShell/Bash do subagente) não viram "passos" do chat
    assert [e for e in events if e["type"] == "tool"] == []


def test_agent_tool_call_is_not_a_chat_tool_step():
    events, _ = replay("read_agent")
    assert all(e.get("name") not in ("Agent", "Task") for e in events if e["type"] == "tool")


# ---------------------------------------------------------------- só ler

def test_read_stream_two_subagents_all_steps_ok_and_read_only_tools():
    events, _ = replay("read_agent")
    cards = cards_of(events)
    assert len(cards) == 2 and all(c["state"] == "done" for c in cards.values())
    names = {s["label"].split(" ")[0] for c in cards.values() for s in c["steps"]}
    assert names <= {"Glob", "Grep", "Read"}
    assert all(s["ok"] is True for c in cards.values() for s in c["steps"])
    assert {c["title"] for c in cards.values()} == {"Contar linhas de a.txt", "Tentar criar hacked.txt"}


def test_read_without_agent_tool_has_no_cards():
    events, parser = replay("read_without_agent")
    assert cards_of(events) == {} and parser.result["result"].startswith("NO AGENT TOOL")


def test_write_forbidden_inside_the_subagent_shows_a_failed_step_not_a_failed_card():
    events, _ = replay("read_write_denied")
    (card,) = cards_of(events).values()
    assert card["state"] == "done" and card["steps"][-1]["label"].startswith("Write") and card["steps"][-1]["ok"] is False


# ---------------------------------------------------------------- segundo plano

def test_background_subagent_is_running_after_launched_and_done_only_at_the_notification():
    parser = new_parser()
    records = fixture_lines("edit_background")
    launched_at = next(i for i, r in enumerate(records) if r.get("type") == "user" and "Async agent launched" in json.dumps(r))
    notified_at = next(i for i, r in enumerate(records) if r.get("subtype") == "task_notification")
    assert launched_at < notified_at
    events = feed_all(parser, records[:notified_at])
    card = cards_of(events)[BACKGROUND_ID]
    assert card["state"] == "running" and card["background"] is True      # "launched" NÃO fecha o cartão
    events += feed_all(parser, records[notified_at:])
    final = cards_of(events)[BACKGROUND_ID]
    assert final["state"] == "done" and final["text"].startswith("O `wc -l` retornou **3**")
    assert final["elapsed_ms"] == 7290 and final["model"] == "claude-sonnet-5-5"


def test_background_run_keeps_the_last_result_as_the_final_answer():
    events, parser = replay("edit_background")
    results = [r for r in fixture_lines("edit_background") if r["type"] == "result"]
    assert [r["result"][:8] for r in results] == ["launched", "O subage"]
    assert results[1]["origin"]["kind"] == "task-notification"
    final = parser.finish(0, "")
    assert final["text"].startswith("O subagente terminou.") and final["model"] == "claude-haiku-5-5"
    assert cards_of(events)[BACKGROUND_ID]["state"] == "done"


# ---------------------------------------------------------------- pedindo: quem pede cada ferramenta

def test_every_tool_use_is_noted_for_the_approval_bridge():
    registry = FakeRegistry()
    events, _ = replay("ask_bridge", registry=registry)
    assert registry.notes[("chat1", ASK_WRITE_ID)] == {"id": ASK_ID, "title": "Criar c.txt e rodar echo ok"}
    assert registry.notes[("chat1", "toolu_014U5pCzYTzAMX2ouZspfvgb")]["id"] == ASK_ID      # o Bash do subagente
    assert registry.notes[("chat1", "toolu_01TC1EPbVjzRqb7SnTMCZyhP")] is None             # o Glob do agente principal
    assert registry.notes[("chat1", ASK_ID)] is None                                       # a própria chamada do Agent
    assert cards_of(events)[ASK_ID]["steps"][0]["label"] == "Write c.txt"


def test_no_chat_id_means_nothing_is_noted():
    registry = FakeRegistry()
    replay("ask_bridge", registry=registry, chat_id=None)
    assert registry.notes == {}


# ---------------------------------------------------------------- estados (os não medidos são sintéticos)

@pytest.mark.parametrize("status,state,reason", [
    ("completed", "done", ""), ("failed", "failed", "status: failed"), ("error", "failed", "status: error"),
    ("killed", "stopped", "parado"), ("stopped", "stopped", "parado"), ("weird_new_status", "failed", "status: weird_new_status"),
])
def test_task_notification_status_maps_to_the_card_state(status, state, reason):
    parser = new_parser()
    events = feed_all(parser, [agent_call(), started(), notification(status=status)])
    card = cards_of(events)["toolu_a"]
    assert card["state"] == state and card.get("reason", "") == reason
    assert cli_backends.subagent_state(status) == state


def test_agent_tool_result_error_fails_the_card_with_the_message():
    parser = new_parser()
    events = feed_all(parser, [agent_call(), started(), {"type": "user", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_a", "is_error": True, "content": "Subagent crashed: boom"}]}}])
    card = cards_of(events)["toolu_a"]
    assert card["state"] == "failed" and "boom" in card["reason"] and "boom" in card["text"]


def test_task_updated_with_a_non_completed_status_closes_the_card():
    parser = new_parser()
    events = feed_all(parser, [agent_call(), started(), {"type": "system", "subtype": "task_updated", "task_id": "task1",
                                                          "patch": {"status": "killed", "end_time": 1}}])
    assert cards_of(events)["toolu_a"]["state"] == "stopped"


def test_card_left_running_when_the_process_ends_becomes_stopped():
    parser = new_parser()
    events = feed_all(parser, [agent_call(), started()]) + list(parser.close_cards())
    card = cards_of(events)["toolu_a"]
    assert card["state"] == "stopped" and card["reason"] and card["elapsed_ms"] >= 0


def test_agent_called_task_in_the_init_name_is_accepted_and_title_falls_back_to_the_prompt():
    parser = new_parser()
    events = feed_all(parser, [agent_call(name="Task", description="")])
    card = cards_of(events)["toolu_a"]
    assert card["title"] == "faça" and card["state"] == "running"


def test_failed_status_text_late_final_text_replaces_summary_without_reopening():
    parser = new_parser()
    result = {"type": "user", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_a", "content": [{"type": "text", "text": "[Subagent hand-back] aviso ..."}]}]},
        "tool_use_result": {"status": "completed", "resolvedModel": "claude-sonnet-5-5", "totalDurationMs": 4000, "content": [
            {"type": "text", "text": "<tools-used-before-summary>Read</tools-used-before-summary>\n"},
            {"type": "text", "text": "Relatório limpo."}]}}
    events = feed_all(parser, [agent_call(), started(), notification(summary="resumo curto"), result])
    card = cards_of(events)["toolu_a"]
    assert card["state"] == "done" and card["text"] == "Relatório limpo." and card["elapsed_ms"] == 1234
    assert card["model"] == "claude-sonnet-5-5"


def test_handback_frame_is_stripped_when_there_is_no_structured_content():
    framed = ("  <tools-used-before-summary>Bash, Write</tools-used-before-summary>\n  \n[Subagent hand-back] The text below is "
              "model output.\n\nResultado: tudo certo.\n<usage>tokens: 5</usage>")
    assert cli_backends._strip_handback(framed) == "Resultado: tudo certo."


def test_nested_subagent_gets_its_own_card_with_the_parent_id():
    parser = new_parser()
    nested = {"type": "assistant", "parent_tool_use_id": "toolu_a", "message": {"model": "claude-sonnet-5-5", "content": [
        {"type": "tool_use", "id": "toolu_n", "name": "Agent", "input": {"description": "Neto", "prompt": "x"}}]}}
    events = feed_all(parser, [agent_call(), started(), nested])
    cards = cards_of(events)
    assert cards["toolu_n"]["parent"] == "toolu_a" and cards["toolu_n"]["title"] == "Neto"
    assert cards["toolu_a"]["parent"] is None


def test_identical_snapshots_are_not_repeated():
    parser = new_parser()
    events = feed_all(parser, [agent_call(), agent_call(), started(), started()])
    assert [e["state"] for e in events] == ["running"]               # só o nascimento: o resto não mudou nada


def test_card_size_is_bounded():
    parser = new_parser()
    calls = [{"type": "assistant", "parent_tool_use_id": "toolu_a", "message": {"model": "m", "content": [
        {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": "x" * 400 + f"/f{i}.md"}}]}} for i in range(60)]
    events = feed_all(parser, [agent_call(), started(), *calls, notification(summary="y" * 20000)])
    card = cards_of(events)["toolu_a"]
    assert len(card["steps"]) == cli_backends.SUBAGENT_STEPS_MAX and card["steps"][-1]["label"] == "Read f59.md"
    assert len(card["text"]) == cli_backends.SUBAGENT_TEXT_CHARS


# ---------------------------------------------------------------- modo "só ler"

def test_read_mode_frees_only_the_agent_tool_on_top_of_the_read_ones(world):
    backend, project, _ = world
    flags = backend.mode_flags({"project_dir": str(project), "mode": "read"})
    assert flags == ["--tools", "Read,Grep,Glob,Agent"]
    assert "Agent" not in " ".join(backend.mode_flags({"project_dir": str(project), "mode": "edit"}))
    ask = backend.mode_flags({"project_dir": str(project), "mode": "ask"})
    assert "--tools" not in ask and "Agent" not in " ".join(ask)


# ---------------------------------------------------------------- pelo processo (CLI falso) e pela cadeia

def test_backend_emits_cards_before_done_and_done_carries_the_main_answer(world):
    backend, project, _ = world
    chat = {"id": "c1", "project_dir": str(project), "mode": "edit", "cli_session": {}}
    events = list(backend.send(chat, "#replay:edit_parallel"))
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "done" and "subagent" in kinds
    assert max(i for i, k in enumerate(kinds) if k == "subagent") < len(kinds) - 1
    assert events[-1]["text"].startswith("Soma: **5 linhas**") and events[-1]["model"] == "claude-haiku-5-5"
    assert {c["state"] for c in cards_of(events).values()} == {"done"}


def test_chain_streams_saves_cards_in_the_chat_and_orders_them_between_the_messages(chain_world):
    cfg, table, _, cid, _ = chain_world
    chats.set_fields(cid, mode="edit")
    events = list(chain.run(cid, "#replay:edit_parallel", config=cfg, backends=table))
    cards = cards_of(events)
    assert set(cards) == {PARALLEL_A, PARALLEL_B} and events[-1]["type"] == "done"
    status_details = [e["detail"] for e in events if e["type"] == "status" and e["phase"] == "ferramenta"]
    assert any("subagente Contar linhas de" in (d or "") for d in status_details)    # "rodando" mostra o passo do subagente
    chat = chats.load(cid)
    saved = [e for e in chat["events"] if e["type"] == "subagent"]
    assert {e["id"] for e in saved} == {PARALLEL_A, PARALLEL_B} and all(e["state"] == "done" for e in saved)
    assert all(e["steps"] and e["text"] and e["model"] == "claude-sonnet-5-5" for e in saved)
    user_ts, answer_ts = (m["ts"] for m in chat["messages"])
    assert all(user_ts <= e["ts"] <= answer_ts for e in saved)          # aparecem entre a pergunta e a resposta
    assert chat["messages"][1]["content"].startswith("Soma: **5 linhas**")
    assert any(step.startswith("subagente «Contar linhas de b.txt» terminou") for step in chat["messages"][1]["tools"])


def test_chain_background_run_answers_with_the_last_result(chain_world):
    cfg, table, _, cid, _ = chain_world
    chats.set_fields(cid, mode="edit")
    events = list(chain.run(cid, "#replay:edit_background", config=cfg, backends=table))
    assert events[-1]["type"] == "done" and events[-1]["text"].startswith("O subagente terminou.")
    (saved,) = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert saved["state"] == "done" and saved["background"] is True


def test_chain_process_dying_with_a_running_card_saves_it_as_stopped(chain_world):
    cfg, table, _, cid, _ = chain_world
    events = list(chain.run(cid, "#subcrash", config=cfg, backends=table))
    assert events[-1]["type"] == "error"
    card = cards_of(events)["toolu_sub1"]
    assert card["state"] == "stopped" and card["title"] == "Ler tudo"
    (saved,) = [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]
    assert saved["state"] == "stopped" and saved["reason"]


# ---------------------------------------------------------------- gravação no chat

def test_upsert_subagent_keeps_one_event_per_id_and_the_first_timestamp(tmp_path, monkeypatch):
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(tmp_path))
    cid = chats.new_chat("claude_code", "sonnet", mode="read")["id"]
    chats.upsert_subagent(cid, {"id": "x1", "title": "A", "state": "done", "steps": [{"label": "Read a", "ok": True}]})
    first = chats.load(cid)["events"][0]
    time.sleep(0.01)
    chats.upsert_subagent(cid, {"id": "x1", "title": "A", "state": "done", "text": "depois", "elapsed_ms": 5,
                                "steps": [{"label": "Read a", "ok": True}]})
    chats.upsert_subagent(cid, {"id": "x2", "title": "B", "state": "inventado", "steps": [{"label": "z" * 500, "ok": "sim"}],
                                "text": "t" * 20000})
    events = chats.load(cid)["events"]
    assert [e["id"] for e in events] == ["x1", "x2"] and events[0]["ts"] == first["ts"] and events[0]["text"] == "depois"
    assert events[1]["state"] == "failed" and events[1]["steps"] == [{"label": "z" * 200, "ok": None}]
    assert len(events[1]["text"]) == chats.SUBAGENT_TEXT_CHARS
    with pytest.raises(ValueError):
        chats.upsert_subagent(cid, {"title": "sem id"})


# ---------------------------------------------------------------- cartão de aprovação com o nome do subagente

@pytest.fixture
def screen():
    events = []
    approval.registry.attach("c1", events.append)
    yield events
    approval.registry.close_chat("c1")


def ask_async(**kw):
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("a", approval.registry.ask(
        "c1", "write", "c.txt", "criar c.txt (1 linhas)", "hello", backend="claude_code", **kw)))
    thread.start()
    return thread, out


def wait_card(events, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        cards = [e for e in events if e["type"] == "approval"]
        if cards:
            return cards[0]
        time.sleep(0.01)
    raise AssertionError("o cartão não apareceu")


def test_approval_card_names_the_subagent_when_the_tool_use_was_already_seen(screen):
    approval.registry.note_tool("c1", "toolu_w", {"id": "toolu_a", "title": "Criar c.txt"})
    thread, out = ask_async(tool_use_id="toolu_w")
    card = wait_card(screen)
    assert card["title"] == "subagente «Criar c.txt» quer criar/substituir c.txt" and card["subagent"] == {"id": "toolu_a", "title": "Criar c.txt"}
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)
    assert out["a"] == "allow"


def test_approval_waits_for_a_tool_use_that_arrives_after_the_request(screen):
    thread, out = ask_async(tool_use_id="toolu_late")
    time.sleep(0.3)
    assert not [e for e in screen if e["type"] == "approval"]       # esperando o stream mostrar o `tool_use`
    approval.registry.note_tool("c1", "toolu_late", {"id": "toolu_a", "title": "Chegou depois"})
    card = wait_card(screen)
    assert card["title"].startswith("subagente «Chegou depois» quer")
    approval.registry.answer("c1", card["id"], "deny")
    thread.join(5)
    assert out["a"] == "deny"


def test_approval_never_blocks_on_an_unknown_tool_use_and_falls_back_to_the_generic_title(screen, monkeypatch):
    monkeypatch.setattr(approval, "SUBAGENT_WAIT_SECONDS", 0.2)
    start = time.monotonic()
    thread, out = ask_async(tool_use_id="toolu_nunca")
    card = wait_card(screen)
    assert time.monotonic() - start < 2 and card["title"] == "claude_code quer criar/substituir c.txt" and "subagente" not in card
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)


def test_main_agent_tool_is_known_and_does_not_wait(screen, monkeypatch):
    monkeypatch.setattr(approval, "SUBAGENT_WAIT_SECONDS", 30)
    approval.registry.note_tool("c1", "toolu_main", None)
    start = time.monotonic()
    thread, _ = ask_async(tool_use_id="toolu_main")
    card = wait_card(screen)
    assert time.monotonic() - start < 2 and card["title"].startswith("claude_code quer")
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)


def test_explicit_subagent_argument_is_for_the_cockpit_own_subagents(screen):
    thread, _ = ask_async(subagent={"id": "sub-1", "title": "Pesquisa"})
    card = wait_card(screen)
    assert card["title"].startswith("subagente «Pesquisa» quer") and card["subagent"]["id"] == "sub-1"
    approval.registry.answer("c1", card["id"], "allow")
    thread.join(5)


# ---------------------------------------------------------------- cartão "rodando" gravado (reabrir com a resposta rodando)

class ScriptedCli(backends_mod.Backend):
    """Agente de CLI falso que emite os cartões de um roteiro [(segundos, retrato)] com o relógio de gravação controlado."""
    kind = "cli"
    session_key = "claude"

    def __init__(self, script, clock):
        super().__init__("claude_code", {"kind": "cli", "model": "m"})
        self.script, self.clock = script, clock

    def usable_for(self, chat):
        return True, ""

    def available(self):
        return True, ""

    def send(self, chat, text, system=None):
        for at, card in self.script:
            self.clock[0] = at
            yield {"type": "subagent", "id": "s1", "parent": None, "title": "Ler prd", "backend": "claude_code",
                   "model": "m", "since": 1.0, "steps": [], **card}
        yield {"type": "done", "text": "pronto", "model": "m", "usage": None, "backend": "claude_code"}


def saved_cards(cid):
    return [e for e in chats.load(cid)["events"] if e["type"] == "subagent"]


def test_running_card_is_saved_first_and_at_most_every_2_seconds_and_terminal_always(tmp_path, monkeypatch):
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(tmp_path / "d"))
    from cockpit import config as cfgmod
    cfg = cfgmod.load_config()
    clock = [0.0]
    monkeypatch.setattr(chain, "_save_clock", lambda: clock[0])
    script = [(0.0, {"state": "running", "step": "Read a"}), (1.0, {"state": "running", "step": "Read b"}),
              (2.5, {"state": "running", "step": "Read c"}), (2.6, {"state": "running", "step": "Read d"}),
              (3.0, {"state": "done", "step": "Read d", "text": "ok", "elapsed_ms": 2000})]
    cid = chats.new_chat("claude_code", "m", project_dir=str(tmp_path), mode="read")["id"]
    gen = chain.run(cid, "x", config=cfg, backends={"claude_code": ScriptedCli(script, clock)})
    steps_on_disk = []
    for event in gen:
        if event["type"] == "subagent":
            (card,) = saved_cards(cid) if saved_cards(cid) else (None,)
            steps_on_disk.append((event["step"], card and card["state"], card and card["step"]))
    assert steps_on_disk == [("Read a", "running", "Read a"),      # a 1ª sempre
                             ("Read b", "running", "Read a"),      # < 2 s depois: não regrava
                             ("Read c", "running", "Read c"),      # 2,5 s depois da 1ª: regrava
                             ("Read d", "running", "Read c"),
                             ("Read d", "done", "Read d")]         # a terminal sempre, trocando o cartão pelo id
    (final,) = saved_cards(cid)
    assert final["state"] == "done" and final["text"] == "ok" and final["elapsed_ms"] == 2000


def test_running_card_saved_while_the_chat_still_runs_is_there_to_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(tmp_path / "d"))
    from cockpit import config as cfgmod
    clock = [0.0]
    monkeypatch.setattr(chain, "_save_clock", lambda: clock[0])
    cid = chats.new_chat("claude_code", "m", project_dir=str(tmp_path), mode="read")["id"]
    gen = chain.run(cid, "x", config=cfgmod.load_config(),
                    backends={"claude_code": ScriptedCli([(0.0, {"state": "running", "step": "Read prd.md"})], clock)})
    for event in gen:
        if event["type"] == "subagent":
            break                                    # "recarreguei a página" com a resposta ainda no meio
    (card,) = saved_cards(cid)
    assert card["state"] == "running" and card["step"] == "Read prd.md" and card["title"] == "Ler prd"
    gen.close()
