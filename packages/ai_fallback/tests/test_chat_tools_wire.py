"""chat_route(..., tools=...) per provider request bodies, parsed calls, replay of the raw
assistant turn, ledger/event rows. Fake HTTP only; the shapes are the measured ones of
the providers' documented tool-call formats."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))
from ai_fallback import chat
from ai_fallback.runtime import Unavailable
from ai_fallback.tests.test_chat import (anthropic_body, compat_body, events, fake, http_error,  # noqa: F401
                                         isolated, rows)
from ai_fallback.tests.test_chat_tools import TOOLS

USER = [{"role": "user", "content": "Leia notas.txt"}]
GEMINI_SIG = {"google": {"thought_signature": "Eo8CCowC"}}


def compat_tool_body(calls=None, finish="tool_calls", content=None, usage=True):
    calls = calls if calls is not None else [
        {"extra_content": GEMINI_SIG, "id": "call_1", "type": "function",
         "function": {"name": "ler_arquivo", "arguments": "{\"caminho\":\"notas.txt\"}"}}]
    message = {"role": "assistant", "tool_calls": calls}
    if content is not None:
        message["content"] = content
    body = {"model": "gemini-3.6-flash", "choices": [{"finish_reason": finish, "message": message}]}
    if usage:
        body["usage"] = {"prompt_tokens": 86, "completion_tokens": 9, "total_tokens": 95}
    return body


def test_compat_sends_tools_and_returns_calls_with_the_raw_assistant_message(monkeypatch):
    sent = []

    def handler(req):
        sent.append(json.loads(req.data))
        return compat_tool_body()
    fake(monkeypatch, handler)
    result = chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k", tools=TOOLS)
    assert sent[0]["tools"] == [{"type": "function", "function": {
        "name": "ler_arquivo", "description": "Lê um arquivo.", "parameters": TOOLS[0]["parameters"]}}]
    assert result["tool_calls"] == [{"id": "call_1", "name": "ler_arquivo", "arguments": {"caminho": "notas.txt"}}]
    assert result["text"] == "" and result["usage"] == {"input_tokens": 86, "output_tokens": 9}
    assert result["assistant"]["tool_calls"][0]["extra_content"] == GEMINI_SIG
    assert rows("SELECT token_group, model, actual, input_tokens, output_tokens FROM token_ledger") == \
        [("gemini", "gemini-3.6-flash", 95, 86, 9)]
    assert events()[0][2] == "ok"


def test_gemini_second_turn_replays_the_raw_message_with_thought_signature(monkeypatch):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.data))
        return compat_tool_body() if len(bodies) == 1 else compat_body("A primeira linha é banana")
    fake(monkeypatch, handler)
    turn1 = chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k", tools=TOOLS)
    messages = USER + [{"role": "assistant", "content": turn1["text"], "tool_calls": turn1["tool_calls"],
                        "raw": turn1["assistant"], "raw_for": "gemini"},
                       {"role": "tool", "tool_call_id": "call_1", "content": "banana\nmaca"}]
    turn2 = chat.chat_route("gemini", messages, model="gemini-3.6-flash", key="k", tools=TOOLS)
    wire = bodies[1]["messages"]
    assert wire[1]["tool_calls"][0]["extra_content"] == GEMINI_SIG  # spike 9.6 sec. 3.1: without it HTTP 400
    assert wire[2] == {"role": "tool", "tool_call_id": "call_1", "content": "banana\nmaca"}
    assert turn2["text"] == "A primeira linha é banana" and turn2["tool_calls"] == []


def test_raw_of_another_provider_is_not_replayed_the_turn_is_rebuilt(monkeypatch):
    bodies = []
    fake(monkeypatch, lambda req: bodies.append(json.loads(req.data)) or compat_body("ok"))
    messages = USER + [{"role": "assistant", "content": "vou ler", "tool_calls": [
        {"id": "call_1", "name": "ler_arquivo", "arguments": {"caminho": "a.txt"}}],
        "raw": {"role": "assistant", "weird": True}, "raw_for": "gemini"},
        {"role": "tool", "tool_call_id": "call_1", "content": "x"}]
    chat.chat_route("groq", messages, model="openai/gpt-oss-120b", key="k", tools=TOOLS)
    assert bodies[0]["messages"][1] == {"role": "assistant", "content": "vou ler", "tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": "ler_arquivo", "arguments": "{\"caminho\": \"a.txt\"}"}}]}


def test_compat_bad_arguments_are_reported_per_call_not_raised(monkeypatch):
    calls = [{"id": "a", "type": "function", "function": {"name": "ler_arquivo", "arguments": "{nao json"}},
             {"id": "b", "type": "function", "function": {"name": "ler_arquivo", "arguments": "[1]"}},
             {"id": "c", "type": "function", "function": {"name": "listar_pasta", "arguments": ""}}]
    fake(monkeypatch, lambda req: compat_tool_body(calls, finish="stop"))
    result = chat.chat_route("groq", USER, model="openai/gpt-oss-120b", key="k", tools=TOOLS)
    assert [(c["id"], c["arguments"], "error" in c) for c in result["tool_calls"]] == \
        [("a", {}, True), ("b", {}, True), ("c", {}, False)]


def test_without_tools_a_tool_call_answer_is_still_incomplete(monkeypatch):
    fake(monkeypatch, lambda req: compat_tool_body())
    with pytest.raises(Unavailable, match="chat_incomplete"):
        chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k")


def test_compat_tools_text_answer_has_empty_tool_calls_and_empty_text_is_still_incomplete(monkeypatch):
    fake(monkeypatch, lambda req: compat_body("pronto"))
    result = chat.chat_route("groq", USER, model="openai/gpt-oss-120b", key="k", tools=TOOLS)
    assert result["tool_calls"] == [] and result["text"] == "pronto"
    fake(monkeypatch, lambda req: compat_body(""))
    with pytest.raises(Unavailable, match="chat_incomplete"):
        chat.chat_route("groq", USER, model="openai/gpt-oss-120b", key="k", tools=TOOLS)


def anthropic_tool_body(stop="tool_use"):
    return {"model": "claude-sonnet-5-5", "stop_reason": stop,
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "ler_arquivo",
                         "input": {"caminho": "notas.txt"}, "caller": {"type": "direct"}}],
            "usage": {"input_tokens": 438, "output_tokens": 57}}


def test_anthropic_tool_use_and_result_blocks(monkeypatch):
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.data))
        return anthropic_tool_body() if len(bodies) == 1 else anthropic_body("banana")
    fake(monkeypatch, handler)
    turn1 = chat.chat_route("anthropic", USER, model="claude-sonnet-5-5", key="sk-ant-x", tools=TOOLS)
    assert bodies[0]["tools"] == [{"name": "ler_arquivo", "description": "Lê um arquivo.",
                                   "input_schema": TOOLS[0]["parameters"]}]
    assert turn1["tool_calls"] == [{"id": "toolu_1", "name": "ler_arquivo", "arguments": {"caminho": "notas.txt"}}]
    messages = USER + [{"role": "assistant", "content": "", "tool_calls": turn1["tool_calls"],
                        "raw": turn1["assistant"], "raw_for": "anthropic"},
                       {"role": "tool", "tool_call_id": "toolu_1", "content": "banana"}]
    turn2 = chat.chat_route("anthropic", messages, model="claude-sonnet-5-5", key="sk-ant-x", tools=TOOLS)
    assert bodies[1]["messages"][1] == {"role": "assistant", "content": turn1["assistant"]}
    assert bodies[1]["messages"][2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "banana"}]}
    assert turn2["text"] == "banana" and turn2["tool_calls"] == []
    assert rows("SELECT input_tokens, output_tokens FROM token_ledger")[0] == (438, 57)


def test_anthropic_parallel_results_share_one_user_message_and_rebuild(monkeypatch):
    bodies = []
    fake(monkeypatch, lambda req: bodies.append(json.loads(req.data)) or anthropic_body("ok"))
    messages = USER + [{"role": "assistant", "content": "lendo", "tool_calls": [
        {"id": "t1", "name": "ler_arquivo", "arguments": {"caminho": "a"}},
        {"id": "t2", "name": "ler_arquivo", "arguments": {"caminho": "b"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "A"}, {"role": "tool", "tool_call_id": "t2", "content": "B"}]
    chat.chat_route("anthropic", messages, model="claude-sonnet-5-5", key="sk-ant-x", tools=TOOLS)
    wire = bodies[0]["messages"]
    assert wire[1]["content"] == [{"type": "text", "text": "lendo"},
                                  {"type": "tool_use", "id": "t1", "name": "ler_arquivo", "input": {"caminho": "a"}},
                                  {"type": "tool_use", "id": "t2", "name": "ler_arquivo", "input": {"caminho": "b"}}]
    assert [b["tool_use_id"] for b in wire[2]["content"]] == ["t1", "t2"] and len(wire) == 3


def test_anthropic_refusal_and_cutoff_with_tools_still_raise(monkeypatch):
    fake(monkeypatch, lambda req: anthropic_tool_body(stop="refusal"))
    with pytest.raises(Unavailable, match="anthropic_refusal"):
        chat.chat_route("anthropic", USER, model="claude-sonnet-5-5", key="sk-ant-x", tools=TOOLS)
    fake(monkeypatch, lambda req: anthropic_tool_body(stop="max_tokens"))
    with pytest.raises(Unavailable, match="anthropic_incomplete"):
        chat.chat_route("anthropic", USER, model="claude-sonnet-5-5", key="sk-ant-x", tools=TOOLS)


def responses_tool_handler(bodies):
    def handler(req):
        data = json.loads(req.data)
        bodies.append((req.full_url, data))
        if req.full_url.endswith("/responses/input_tokens"):
            return {"input_tokens": 79}
        if sum(1 for url, _ in bodies if not url.endswith("/input_tokens")) == 1:
            return {"status": "completed", "model": "gpt-5.6-terra", "usage": {"input_tokens": 79, "output_tokens": 34},
                    "output": [{"id": "fc_1", "type": "function_call", "status": "completed",
                                "arguments": "{\"caminho\":\"notas.txt\"}", "call_id": "call_9", "name": "ler_arquivo"}]}
        return {"status": "completed", "model": "gpt-5.6-terra", "usage": {"input_tokens": 132, "output_tokens": 12},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "banana"}]}]}
    return handler


def test_responses_function_call_and_output_items(monkeypatch):
    bodies = []
    fake(monkeypatch, responses_tool_handler(bodies))
    turn1 = chat.chat_route("api", USER, model="gpt-5.6-terra", key="sk-test", tools=TOOLS)
    expected = [{"type": "function", "name": "ler_arquivo", "description": "Lê um arquivo.",
                 "parameters": TOOLS[0]["parameters"]}]
    assert bodies[0][1]["tools"] == expected and bodies[1][1]["tools"] == expected  # the count call sees them too
    assert turn1["tool_calls"] == [{"id": "call_9", "name": "ler_arquivo", "arguments": {"caminho": "notas.txt"}}]
    messages = USER + [{"role": "assistant", "content": "", "tool_calls": turn1["tool_calls"],
                        "raw": turn1["assistant"], "raw_for": "api"},
                       {"role": "tool", "tool_call_id": "call_9", "content": "banana"}]
    turn2 = chat.chat_route("api", messages, model="gpt-5.6-terra", key="sk-test", tools=TOOLS)
    items = bodies[3][1]["input"]
    assert items[1] == turn1["assistant"][0]
    assert items[2] == {"type": "function_call_output", "call_id": "call_9", "output": "banana"}
    assert turn2["text"] == "banana"
    assert len(rows("SELECT * FROM token_ledger")) == 2


def test_responses_rebuilds_function_call_items_without_raw(monkeypatch):
    bodies = []
    fake(monkeypatch, responses_tool_handler(bodies))
    messages = USER + [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_9", "name": "ler_arquivo", "arguments": {"caminho": "n.txt"}}]},
        {"role": "tool", "tool_call_id": "call_9", "content": "x"}]
    chat.chat_route("api", messages, model="gpt-5.6-terra", key="sk-test", tools=TOOLS)
    assert bodies[0][1]["input"][1] == {"type": "function_call", "call_id": "call_9", "name": "ler_arquivo",
                                        "arguments": "{\"caminho\": \"n.txt\"}"}


@pytest.mark.parametrize("tools", [[], "x", [{"name": "a"}],
                                   [{"name": "bad name", "description": "d", "parameters": {}}], [None]])
def test_bad_tools_are_value_errors_before_any_network(tools):
    with pytest.raises(ValueError):
        chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k", tools=tools)


@pytest.mark.parametrize("messages", [
    [{"role": "assistant", "content": "oi"}],                                   # last must be user/tool
    [{"role": "user", "content": "x"}, {"role": "tool", "tool_call_id": "z", "content": "r"}],  # unknown call id
    [{"role": "user", "content": "x"}, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "a", "name": "n", "arguments": "texto"}]}],
    [{"role": "system", "content": "x"}],
])
def test_bad_tool_messages_are_value_errors(messages):
    with pytest.raises(ValueError):
        chat.chat_route("gemini", messages, model="gemini-3.6-flash", key="k", tools=TOOLS)


def test_tool_calls_respect_the_app_daily_budget_and_http_errors_like_before(monkeypatch):
    fake(monkeypatch, lambda req: compat_tool_body())
    chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k", tools=TOOLS, daily_requests=1)
    with pytest.raises(Unavailable, match="chat_daily_budget"):
        chat.chat_route("gemini", USER, model="gemini-3.6-flash", key="k", tools=TOOLS, daily_requests=1)
    fake(monkeypatch, lambda req: http_error(req, 429))
    with pytest.raises(Unavailable, match="chat_http_429"):
        chat.chat_route("groq", USER, model="openai/gpt-oss-120b", key="k", tools=TOOLS)
    assert events()[-1][2] == "unavailable"
