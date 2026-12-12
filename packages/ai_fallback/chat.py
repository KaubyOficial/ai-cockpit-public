"""Multi-message chat on top of the shared ai_fallback layer (AI Cockpit).

Additive only: nothing in runtime.py / extras.py changes. complete() keeps working on one
prompt; this module adds ONE provider call over a list of messages, the same keys, the same
token_ledger and the same cooldown table, so the app and the production respect each other.

chat_route() calls a single provider and raises Unavailable / RuntimeError. It never chooses a
chain and never writes a cooldown (that belongs to the caller). Prompts, answers and keys never
enter an event, a ledger row or an exception message. Stdlib only.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

from . import runtime
from .runtime import Unavailable

# Default OpenAI-compatible bases. Other ids (openrouter, nvidia, a local FCC) pass base_url.
DEFAULT_BASES = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",  # measured PASS, spike 0.5
    "groq": "https://api.groq.com/openai/v1",
}
# A colon is allowed (OpenRouter ids such as "vendor/model:free"); extras.call's set otherwise.
_MODEL_RE = re.compile(r"[a-zA-Z0-9/._:-]+")
_ROLES = ("user", "assistant")
_COMPAT_AVAILABILITY = (401, 402, 403, 404, 413, 429, 500, 502, 503, 504)
_ANTHROPIC_AVAILABILITY = (401, 402, 403, 404, 408, 413, 429, 500, 502, 503, 504, 529)
# Unavailable reasons about this one request, not about the route: never pause the route for them.
PER_REQUEST_REASONS = frozenset({
    "anthropic_refusal", "anthropic_incomplete", "anthropic_http_413",
    "chat_incomplete", "chat_http_413", "chat_daily_budget"})
DEFAULT_COOLDOWN_SECONDS = 300
# Cloudflare in front of Groq answers HTTP 403 "error code: 1010" to urllib's default
# `Python-urllib/x.y` agent (measured by Story 1.3); any explicit agent gets 200.
USER_AGENT = "ai-fallback/1.0 (+ai-cockpit)"


# ---------------------------------------------------------------- cooldown (same table as complete())

def _with_con(con, work):
    if con is not None:
        return work(con)
    own = runtime._db()
    try:
        return work(own)
    finally:
        own.close()


def cooldown_until(provider, *, con=None):
    """Epoch seconds until which `provider` is paused, or None when absent or already expired."""
    row = _with_con(con, lambda c: c.execute("SELECT until FROM cooldown WHERE provider=?", (provider,)).fetchone())
    return row[0] if row and row[0] > time.time() else None


def set_cooldown(provider, seconds=DEFAULT_COOLDOWN_SECONDS, *, con=None):
    """Pause `provider` for `seconds` (default 300, as complete() does). Returns the epoch end."""
    if type(seconds) not in (int, float) or seconds <= 0:
        raise ValueError("seconds deve ser positivo")
    until = time.time() + seconds

    def work(c):
        c.execute("INSERT OR REPLACE INTO cooldown VALUES(?,?)", (provider, until))
        c.commit()
    _with_con(con, work)
    return until


def clear_cooldown(provider, *, con=None):
    def work(c):
        c.execute("DELETE FROM cooldown WHERE provider=?", (provider,))
        c.commit()
    _with_con(con, work)


def is_per_request(exc, provider=None):
    """True when the failure concerns only this request (refusal, cut-off, too large, daily
    ceiling) and must not pause the route; mirrors complete(). The paid OpenAI route ("api") is
    never paused by complete() either, because its budgets are re-evaluated on every request."""
    return provider == "api" or str(exc) in PER_REQUEST_REASONS


# ---------------------------------------------------------------- helpers

def _check_messages(messages, system):
    if not isinstance(messages, (list, tuple)) or not messages:
        raise ValueError("messages deve ser uma lista não vazia")
    clean = []
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in _ROLES \
                or not isinstance(item.get("content"), str) or not item["content"].strip():
            raise ValueError("Cada mensagem precisa de role user|assistant e content em texto")
        clean.append({"role": item["role"], "content": item["content"]})
    if clean[-1]["role"] != "user":
        raise ValueError("A última mensagem deve ser do usuário")
    if system is not None and (not isinstance(system, str) or not system.strip()):
        raise ValueError("system deve ser texto não vazio ou None")
    return clean


def _check_model(model):
    if not isinstance(model, str) or not _MODEL_RE.fullmatch(model):
        raise ValueError("ID de modelo inválido")


def _check_limit(name, value, low, high):
    if value is not None and (type(value) is not int or not low <= value <= high):
        raise ValueError(f"{name} deve ser inteiro entre {low} e {high}")


def _fingerprint(messages, system):
    blob = json.dumps([system, messages], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _nonneg(value):
    return value if type(value) is int and value >= 0 else None


def _network_errors():
    return (urllib.error.URLError, OSError, http.client.HTTPException)


def _ledger_row(con, provider, model, inp, out):
    con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual,input_tokens,output_tokens)"
                " VALUES(?,?,?,?,?,?,?)", (runtime._day(), provider, model, inp + out, inp + out, inp, out))
    con.commit()


# ---------------------------------------------------------------- tools (Story 9.6, additive)
# With `tools`, messages use ONE neutral shape that each provider function converts:
#   {"role": "user", "content": str}
#   {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments": dict}],
#    "raw": <result["assistant"] of that call>, "raw_for": <provider that produced it>}
#   {"role": "tool", "tool_call_id": str, "content": str}
# `raw` is replayed verbatim when `raw_for` equals the provider being called (Gemini rejects a
# function call replayed without its `extra_content.google.thought_signature`, spike 9.6 sec. 3.1;
# Anthropic wants its tool_use blocks back; Responses wants its function_call items back) and is
# rebuilt from `tool_calls` otherwise (another provider took over the loop).
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _check_tools(tools):
    if not isinstance(tools, (list, tuple)) or not tools:
        raise ValueError("tools deve ser uma lista não vazia")
    clean = []
    for tool in tools:
        if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                or not _TOOL_NAME_RE.fullmatch(tool["name"]) or not isinstance(tool.get("description"), str)
                or not isinstance(tool.get("parameters"), dict)):
            raise ValueError("Cada ferramenta precisa de name, description (texto) e parameters (JSON Schema)")
        clean.append({"name": tool["name"], "description": tool["description"], "parameters": tool["parameters"]})
    return clean


def _check_tool_messages(messages, system):
    if not isinstance(messages, (list, tuple)) or not messages:
        raise ValueError("messages deve ser uma lista não vazia")
    clean, open_ids = [], set()
    for item in messages:
        role = item.get("role") if isinstance(item, dict) else None
        if role == "user":
            if not isinstance(item.get("content"), str) or not item["content"].strip():
                raise ValueError("Cada mensagem precisa de content em texto")
            clean.append({"role": "user", "content": item["content"]})
        elif role == "assistant":
            content, calls = item.get("content", ""), item.get("tool_calls")
            if not isinstance(content, str) or (not calls and not content.strip()):
                raise ValueError("Cada mensagem precisa de content em texto")
            entry = {"role": "assistant", "content": content}
            if calls:
                if not isinstance(calls, (list, tuple)):
                    raise ValueError("tool_calls deve ser uma lista")
                entry["tool_calls"] = []
                for call in calls:
                    if (not isinstance(call, dict) or not isinstance(call.get("id"), str) or not call["id"]
                            or not isinstance(call.get("name"), str) or not isinstance(call.get("arguments"), dict)):
                        raise ValueError("tool_call precisa de id, name e arguments (objeto)")
                    entry["tool_calls"].append({"id": call["id"], "name": call["name"],
                                                "arguments": call["arguments"]})
                open_ids = {c["id"] for c in entry["tool_calls"]}
                if item.get("raw") is not None and isinstance(item.get("raw_for"), str):
                    entry["raw"], entry["raw_for"] = item["raw"], item["raw_for"]
            clean.append(entry)
        elif role == "tool":
            if (not isinstance(item.get("tool_call_id"), str) or item["tool_call_id"] not in open_ids
                    or not isinstance(item.get("content"), str)):
                raise ValueError("Mensagem tool precisa de tool_call_id de uma chamada anterior e content em texto")
            clean.append({"role": "tool", "tool_call_id": item["tool_call_id"], "content": item["content"]})
        else:
            raise ValueError("Cada mensagem precisa de role user|assistant|tool")
    if clean[-1]["role"] not in ("user", "tool"):
        raise ValueError("A última mensagem deve ser do usuário ou resultado de ferramenta")
    if system is not None and (not isinstance(system, str) or not system.strip()):
        raise ValueError("system deve ser texto não vazio ou None")
    return clean


def _parse_arguments(raw):
    """(dict, erro|None) de `arguments` como o provedor manda (string JSON ou já objeto)."""
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return {}, "argumentos não são JSON válido"
        if isinstance(value, dict):
            return value, None
    return {}, "argumentos devem ser um objeto JSON"


def _call(call_id, name, raw_arguments, position):
    arguments, error = _parse_arguments(raw_arguments)
    entry = {"id": call_id if isinstance(call_id, str) and call_id else f"call_{position}",
             "name": name if isinstance(name, str) else "", "arguments": arguments}
    if error:
        entry["error"] = error
    return entry


def _replays(message, provider):
    return message.get("raw") is not None and message.get("raw_for") == provider


def _json_args(arguments):
    return json.dumps(arguments, ensure_ascii=False)


# ---------------------------------------------------------------- Anthropic Messages API

def _anthropic_wire(messages):
    """Neutral tool-aware messages -> Messages API (tool results of one turn share one user message)."""
    wire = []
    for m in messages:
        if m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if wire and wire[-1]["role"] == "user" and isinstance(wire[-1]["content"], list):
                wire[-1]["content"].append(block)
            else:
                wire.append({"role": "user", "content": [block]})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            if _replays(m, "anthropic"):
                content = m["raw"]
            else:
                content = ([{"type": "text", "text": m["content"]}] if m["content"].strip() else []) + [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]}
                    for c in m["tool_calls"]]
            wire.append({"role": "assistant", "content": content})
        else:
            wire.append({"role": m["role"], "content": m["content"]})
    return wire


def _chat_anthropic(messages, model, system, key, timeout, max_output, con, tools=None):
    key = key if key is not None else runtime._anthropic_key()
    if not key or re.search(r"\s", key):
        raise Unavailable("anthropic_key_invalid")
    if max_output is None:
        max_output = int(os.environ.get("AI_FALLBACK_ANTHROPIC_MAX_TOKENS", "32000"))
        if not 1024 <= max_output <= 64000:
            raise ValueError("AI_FALLBACK_ANTHROPIC_MAX_TOKENS deve estar entre 1024 e 64000")
    payload = {"model": model, "max_tokens": max_output,
               "messages": _anthropic_wire(messages) if tools else messages}
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                            for t in tools]
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json",
               "User-Agent": USER_AGENT}
    if model in runtime.REFUSAL_FALLBACK_MODELS:
        payload["fallbacks"] = "default"
        headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
    req = urllib.request.Request(runtime.ANTHROPIC_URL, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in _ANTHROPIC_AVAILABILITY:
            raise Unavailable(f"anthropic_http_{exc.code}") from None
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
        except (ValueError, AttributeError, OSError):
            detail = ""
        if re.search(r"credit balance|billing|spend limit|usage limit", detail, re.I):
            raise Unavailable("anthropic_credit") from None
        raise RuntimeError(f"Anthropic API HTTP {exc.code}; verificar configuração") from None
    except _network_errors():
        raise Unavailable("anthropic_network") from None
    except ValueError:
        raise Unavailable("anthropic_bad_response") from None
    usage = data.get("usage") or {}
    parts = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens",
                                    "cache_read_input_tokens", "output_tokens")]
    inp = out = None
    if all(type(n) is int and n >= 0 for n in (parts[0], parts[3])):
        inp = sum(n for n in parts[:3] if type(n) is int and n >= 0)
        out = parts[3]
        _ledger_row(con, "anthropic", data.get("model") or model, inp, out)
    stop = data.get("stop_reason")
    if stop == "refusal":
        raise Unavailable("anthropic_refusal")
    text = "".join(part.get("text", "") for part in data.get("content", []) if part.get("type") == "text")
    if tools:
        calls = [_call(part.get("id"), part.get("name"), part.get("input"), n)
                 for n, part in enumerate((p for p in data.get("content", []) if isinstance(p, dict)
                                           and p.get("type") == "tool_use"), 1)]
        if calls and stop in ("tool_use", "end_turn"):
            return {"text": text, "model": data.get("model") or model,
                    "usage": {"input_tokens": inp, "output_tokens": out},
                    "tool_calls": calls, "assistant": data.get("content")}
    if stop != "end_turn" or not text.strip():
        raise Unavailable("anthropic_incomplete")
    result = {"text": text, "model": data.get("model") or model,
              "usage": {"input_tokens": inp, "output_tokens": out}}
    if tools:
        result["tool_calls"], result["assistant"] = [], data.get("content")
    return result


# ---------------------------------------------------------------- OpenAI Responses API (paid "api")

def _openai_key(key):
    if key is not None:
        return key
    value = os.environ.get("OPENAI_API_KEY", "").strip()
    if value:
        return value
    path = Path(os.environ.get("AI_FALLBACK_KEY_FILE", str(runtime.KEY_FILE)))
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError:
        raise Unavailable("paid_key_unavailable") from None
    found = re.findall(r"(?<![\w-])sk-[A-Za-z0-9_-]+", raw)
    if len(found) != 1:
        raise Unavailable("paid_key_file_ambiguous")
    return found[0]


def _post_responses(endpoint, payload, key, timeout):
    """Same behaviour as runtime._post_api, plus the User-Agent (runtime stays untouched)."""
    req = urllib.request.Request("https://api.openai.com/v1/" + endpoint,
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                          "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429, 500, 502, 503, 504):
            raise Unavailable(f"paid_http_{exc.code}") from None
        raise RuntimeError(f"OpenAI API HTTP {exc.code}; verificar configuração") from None
    except _network_errors():
        raise Unavailable("paid_network") from None
    except ValueError:
        raise Unavailable("paid_bad_response") from None


def _responses_items(messages):
    """Neutral tool-aware messages -> Responses `input` items."""
    items = []
    for m in messages:
        if m["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            if _replays(m, "api"):
                items.extend(m["raw"])
            else:
                if m["content"].strip():
                    items.append({"role": "assistant", "content": [{"type": "output_text", "text": m["content"]}]})
                items.extend({"type": "function_call", "call_id": c["id"], "name": c["name"],
                              "arguments": _json_args(c["arguments"])} for c in m["tool_calls"])
        else:
            kind = "input_text" if m["role"] == "user" else "output_text"
            items.append({"role": m["role"], "content": [{"type": kind, "text": m["content"]}]})
    return items


def _chat_api(messages, model, system, key, timeout, max_output, effort, con, tools=None):
    runtime.token_group(model)  # fail before reading a key or contacting an unbudgeted model
    key = _openai_key(key)
    if max_output is None:
        max_output = int(os.environ.get("AI_FALLBACK_MAX_OUTPUT_TOKENS", "16384"))
        if not 256 <= max_output <= 32768:
            raise ValueError("AI_FALLBACK_MAX_OUTPUT_TOKENS deve estar entre 256 e 32768")
    items = _responses_items(messages) if tools else \
        [{"role": m["role"], "content": [{"type": "input_text" if m["role"] == "user" else "output_text",
                                          "text": m["content"]}]} for m in messages]
    payload = {"model": model, "store": False, "max_output_tokens": max_output, "input": items}
    if system:
        payload["instructions"] = system
    if tools:
        payload["tools"] = [{"type": "function", "name": t["name"], "description": t["description"],
                             "parameters": t["parameters"]} for t in tools]
    if effort:
        payload["reasoning"] = {"effort": effort}
    counted = _post_responses("responses/input_tokens",
                                {k: v for k, v in payload.items() if k != "max_output_tokens" and k != "store"},
                                key, timeout)
    reservation = runtime._reserve(con, model, counted.get("input_tokens"), max_output)
    data = _post_responses("responses", payload, key, timeout)
    runtime._settle(con, reservation, data.get("usage"))
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if data.get("status") != "completed":
        raise Unavailable("chat_incomplete")
    text = "\n".join(item["text"] for output in data.get("output", []) if output.get("type") == "message"
                     for item in output.get("content", []) if item.get("type") == "output_text")
    calls = []
    if tools:
        calls = [_call(item.get("call_id"), item.get("name"), item.get("arguments"), n)
                 for n, item in enumerate((o for o in data.get("output", []) if isinstance(o, dict)
                                           and o.get("type") == "function_call"), 1)]
    if not text.strip() and not calls:
        raise Unavailable("chat_incomplete")
    result = {"text": text, "model": data.get("model") or model,
              "usage": {"input_tokens": _nonneg(usage.get("input_tokens")),
                        "output_tokens": _nonneg(usage.get("output_tokens"))}}
    if tools:
        result["tool_calls"], result["assistant"] = calls, data.get("output")
    return result


# ---------------------------------------------------------------- OpenAI-compatible /chat/completions

def _compat_key(provider, key):
    if key is not None:
        value = key
    else:
        value = ""
        try:
            from . import extras
            path = (extras.config().get(provider) or {}).get("key_file")
        except (OSError, ValueError, AttributeError):
            path = None
        if path:  # the key file wins over the environment
            try:
                value = Path(path).read_text(encoding="utf-8-sig").strip()
            except OSError:
                value = ""
        if not value:
            value = os.environ.get(re.sub(r"[^A-Za-z0-9]", "_", provider).upper() + "_API_KEY", "").strip()
    if not value:
        raise Unavailable("chat_key_missing")
    if re.search(r"\s", value):
        raise Unavailable("chat_key_invalid")
    return value


def _default_max_output(provider):
    try:
        from . import extras
        value = (extras.config().get(provider) or {}).get("max_output_tokens")
    except (OSError, ValueError, AttributeError):
        value = None
    return value if type(value) is int and value > 0 else 4096


def _text_of(content):
    """Text of an OpenAI-style message.content: a string, or a list of blocks of which only the
    text ones count (a `thinking`/reasoning block before the answer is ignored)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b["text"] for b in content
                       if isinstance(b, dict) and b.get("type") in ("text", "output_text") and isinstance(b.get("text"), str))
    return ""


def _reserve_budget(con, provider, model, estimate, daily_tokens, daily_requests):
    con.execute("BEGIN IMMEDIATE")
    try:
        count, used = con.execute("SELECT COUNT(*),COALESCE(SUM(COALESCE(actual,reserved)),0) FROM token_ledger"
                                  " WHERE day=? AND token_group=?", (runtime._day(), provider)).fetchone()
        if (daily_requests is not None and count >= daily_requests) or \
                (daily_tokens is not None and used + estimate > daily_tokens):
            raise Unavailable("chat_daily_budget")
        row = con.execute("INSERT INTO token_ledger(day,token_group,model,reserved) VALUES(?,?,?,?)",
                          (runtime._day(), provider, model, estimate))
        con.commit()
        return row.lastrowid
    except BaseException:
        con.rollback()
        raise


def _compat_wire(provider, messages):
    """Neutral tool-aware messages -> OpenAI chat/completions messages."""
    wire = []
    for m in messages:
        if m["role"] == "tool":
            wire.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            if _replays(m, provider) and isinstance(m["raw"], dict):
                wire.append({k: v for k, v in m["raw"].items() if v is not None})
            else:
                entry = {"role": "assistant", "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": _json_args(c["arguments"])}}
                    for c in m["tool_calls"]]}
                if m["content"].strip():
                    entry["content"] = m["content"]
                wire.append(entry)
        else:
            wire.append({"role": m["role"], "content": m["content"]})
    return wire


def _chat_compat(provider, messages, model, system, base_url, key, timeout, max_output,
                 daily_tokens, daily_requests, con, tools=None):
    base = base_url or DEFAULT_BASES.get(provider)
    if not base:
        raise ValueError(f"Provedor sem base_url conhecida: {provider}")
    if not re.match(r"https?://[^\s]+$", base):
        raise ValueError("base_url inválida")
    key = _compat_key(provider, key)
    if max_output is None:
        max_output = _default_max_output(provider)
    wire = ([{"role": "system", "content": system}] if system else []) + \
        (_compat_wire(provider, messages) if tools else messages)
    payload = {"model": model, "messages": wire, "max_tokens": max_output}
    if tools:
        payload["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                              "parameters": t["parameters"]}} for t in tools]
    body = json.dumps(payload).encode("utf-8")
    reservation = None
    if daily_tokens is not None or daily_requests is not None:
        reservation = _reserve_budget(con, provider, model, len(body) // 4 + max_output,
                                      daily_tokens, daily_requests)
    req = urllib.request.Request(base.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                          "User-Agent": USER_AGENT})

    def release():  # the provider refused before generating: give the reservation back
        if reservation is not None:
            con.execute("DELETE FROM token_ledger WHERE id=? AND actual IS NULL", (reservation,))
            con.commit()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        release()
        if exc.code in _COMPAT_AVAILABILITY:
            raise Unavailable(f"chat_http_{exc.code}") from None
        raise RuntimeError(f"Provedor {provider} HTTP {exc.code}; verificar configuração") from None
    except _network_errors():  # timeout may already have been billed: keep the reservation
        raise Unavailable("chat_network") from None
    except ValueError:
        raise Unavailable("chat_bad_response") from None
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    inp, out = _nonneg(usage.get("prompt_tokens")), _nonneg(usage.get("completion_tokens"))
    total = _nonneg(usage.get("total_tokens"))
    if total is None and inp is not None and out is not None:
        total = inp + out
    if total is not None:
        if reservation is not None:
            con.execute("UPDATE token_ledger SET actual=?, input_tokens=?, output_tokens=? WHERE id=?",
                        (total, inp, out, reservation))
            con.commit()
        else:
            con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual,input_tokens,output_tokens)"
                        " VALUES(?,?,?,?,?,?,?)", (runtime._day(), provider, model, total, total, inp, out))
            con.commit()
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    text = _text_of(message.get("content"))
    answered = data.get("model") if isinstance(data.get("model"), str) and data.get("model") else model
    if tools:
        # with tools finish_reason is "tool_calls" (measured: Gemini, Groq, NIM, OpenRouter), content absent
        raw_calls = message.get("tool_calls")
        calls = [_call(item.get("id"), item["function"].get("name"), item["function"].get("arguments"), n)
                 for n, item in enumerate(raw_calls if isinstance(raw_calls, list) else [], 1)
                 if isinstance(item, dict) and isinstance(item.get("function"), dict)]
        if calls and choice.get("finish_reason") in ("tool_calls", "stop"):
            return {"text": text, "model": answered, "usage": {"input_tokens": inp, "output_tokens": out},
                    "tool_calls": calls, "assistant": message}
    if choice.get("finish_reason") != "stop" or not text.strip():
        raise Unavailable("chat_incomplete")
    result = {"text": text, "model": answered, "usage": {"input_tokens": inp, "output_tokens": out}}
    if tools:
        result["tool_calls"], result["assistant"] = [], message
    return result


# ---------------------------------------------------------------- public entry

def chat_route(provider, messages, *, model, system=None, base_url=None, key=None, timeout=120,
               max_output_tokens=None, daily_tokens=None, daily_requests=None, effort=None, con=None,
               tools=None):
    """One call to ONE provider over a message list.

    provider: "anthropic" (Messages API), "api" (OpenAI Responses, paid, shares the production
    token ceilings), or any OpenAI-compatible id ("gemini", "groq" with default bases;
    "openrouter", "nvidia", local gateways with base_url). Returns
    {"text", "model", "usage": {"input_tokens", "output_tokens"}} (usage values may be None).
    Raises Unavailable (reason in str(exc); see is_per_request) or RuntimeError (configuration,
    do not switch backend) or ValueError (bad arguments). Writes token_ledger and an event whose
    `request` is a short hash of the messages, never their text. Records no cooldown.

    daily_tokens / daily_requests (OpenAI-compatible providers only): app-side ceiling counted in
    token_ledger under token_group=provider; over it -> Unavailable("chat_daily_budget").
    effort: only for provider "api" (Responses `reasoning.effort`).

    tools (optional, additive): [{"name", "description", "parameters": JSON Schema}], the same list for
    every provider. Messages then use the neutral tool shape described above `_check_tools`, and the
    return gains "tool_calls": [{"id", "name", "arguments": dict, "error"?}] (empty when the model
    answered in text) and "assistant": the raw assistant turn to hand back as `raw` on the next call.
    With a tool call "text" may be empty. Without `tools` nothing changes, byte for byte.
    """
    if tools is not None:
        tools = _check_tools(tools)
        clean = _check_tool_messages(messages, system)
    else:
        clean = _check_messages(messages, system)
    _check_model(model)
    _check_limit("max_output_tokens", max_output_tokens, 1, 64000)
    _check_limit("daily_tokens", daily_tokens, 1, 10**12)
    _check_limit("daily_requests", daily_requests, 1, 10**9)
    if not isinstance(provider, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", provider):
        raise ValueError("provider inválido")
    if provider in ("anthropic", "api") and (daily_tokens is not None or daily_requests is not None):
        raise ValueError("daily_tokens/daily_requests só valem para provedores OpenAI-compatíveis")
    if effort is not None and provider != "api":
        raise ValueError("effort só vale para o provedor api")
    request = _fingerprint(clean, system)
    own = con is None
    con = runtime._db() if own else con
    try:
        try:
            if provider == "anthropic":
                result = _chat_anthropic(clean, model, system, key, timeout, max_output_tokens, con, tools)
            elif provider == "api":
                result = _chat_api(clean, model, system, key, timeout, max_output_tokens, effort, con, tools)
            else:
                result = _chat_compat(provider, clean, model, system, base_url, key, timeout,
                                      max_output_tokens, daily_tokens, daily_requests, con, tools)
        except Unavailable:
            runtime._event(con, provider, model, "unavailable", request)
            raise
        runtime._event(con, provider, result["model"], "ok", request)
        return result
    finally:
        if own:
            con.close()
