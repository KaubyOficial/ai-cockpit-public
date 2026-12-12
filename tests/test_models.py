"""Story 10.1 — níveis de modelo e a medição deles (`cockpit/models.py`), sem rede nem CLI de verdade."""
import json

import pytest

from cockpit import backends, models
from cockpit import config as cfgmod
from cockpit.__main__ import main


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(models, "RETRY_PAUSE", 0)
    monkeypatch.setattr(models, "_error_body", lambda backend, entry: "")   # nada de rede nos testes


@pytest.fixture
def cfg():
    return cfgmod.load_config()


@pytest.fixture
def table():
    return models.load_models()


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for backend_id, c in cfgmod.load_config()["backends"].items():
        if "key_file" in c:
            (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())


def good_route(record=None, calls_tool=True):
    def route(provider, messages, **kwargs):
        if record is not None:
            record.append({"provider": provider, **kwargs})
        if kwargs.get("tools"):
            calls = ([{"id": "c1", "name": "ler_arquivo", "arguments": {"caminho": "notas.txt"}}]
                     if calls_tool else [])
            return {"text": "", "model": kwargs["model"], "tool_calls": calls,
                    "usage": {"input_tokens": 50, "output_tokens": 9}}
        return {"text": "OK", "model": kwargs["model"], "usage": {"input_tokens": 7, "output_tokens": 2}}
    return route


# ---------------------------------------------------------------- tabela

def test_table_matches_decision(table, cfg):
    assert set(table["claude_code"]) == {"simples", "dia", "parrudo", "inteligente"}
    assert table["claude_code"]["parrudo"] == {"model": "claude-opus-5-5", "effort": None, "label": "Opus 5.5"}
    assert table["claude_code"]["inteligente"]["model"] == "claude-fable-5-2"
    assert table["codex"]["dia"]["model"] == table["codex"]["parrudo"]["model"] == "gpt-6.1-sol"
    assert table["codex"]["parrudo"]["effort"] == "xhigh" and table["codex"]["dia"]["effort"] is None
    assert table["codex"]["inteligente"]["model"] == "gpt-6-astra"
    assert set(table["groq"]) == {"simples", "dia", "parrudo"}   # Groq: só 3 modelos de chat
    assert table["gemini"]["inteligente"]["model"] == "gemini-pro-latest"
    assert "claude_code_fcc" not in table and "fcc" not in table   # FCC: sem troca
    assert set(table) <= set(cfg["backends"])


def test_defaults_of_backends_json_are_unchanged(cfg):
    assert cfg["backends"]["codex"]["model"] == "gpt-5.6-terra"   # decisão 9.2: o ⚙ não muda
    assert cfg["backends"]["claude_code"]["model"] == "sonnet"


def test_every_default_model_is_in_its_table(table, cfg):
    """O modelo de hoje de cada backend com troca existe na tabela (em algum nível)."""
    for bid in ("gemini", "groq", "nvidia", "openrouter", "anthropic", "api"):
        assert cfg["backends"][bid]["model"] in {t["model"] for t in table[bid].values()}, bid


@pytest.mark.parametrize("bad, text", [
    ({"x": {"turbo": {"model": "m", "label": "l"}}}, "nível desconhecido"),
    ({"x": {"dia": {"label": "l"}}}, "falta 'model'"),
    ({"x": {"dia": {"model": "m"}}}, "falta 'label'"),
    ({"x": {"dia": {"model": "m", "label": "l", "effort": 3}}}, "'effort'"),
    ({"x": {}}, "objeto com níveis"),
    ([], "raiz"),
])
def test_load_models_rejects_bad_files(tmp_path, bad, text):
    path = tmp_path / "models.json"
    path.write_bytes(json.dumps(bad).encode())
    with pytest.raises(models.ModelsError, match=text):
        models.load_models(path)


def test_load_models_missing_and_invalid_json(tmp_path):
    with pytest.raises(models.ModelsError, match="não foi possível ler"):
        models.load_models(tmp_path / "nao-existe.json")
    (tmp_path / "ruim.json").write_bytes(b"{")
    with pytest.raises(models.ModelsError, match="JSON inválido"):
        models.load_models(tmp_path / "ruim.json")


# ---------------------------------------------------------------- motivos

def test_describe_failure_maps_reasons():
    U = backends.Unavailable
    assert models.describe_failure(U("chat_http_404")).startswith("404 modelo")
    assert models.describe_failure(U("chat_http_429")).startswith("429")
    assert models.describe_failure(U("paid_http_402")).startswith("402")
    assert models.describe_failure(U("chat_http_599")) == "HTTP 599"
    assert "grupos de tokens" in models.describe_failure(U("paid_model_without_token_budget"))
    assert models.describe_failure(RuntimeError("Provedor x HTTP 400; verificar")).startswith("400")
    assert models.describe_failure(ValueError("segredo secret-groq-0123456789")).startswith("ValueError")


# ---------------------------------------------------------------- HTTP

def test_probe_http_ok_with_tool(cfg, table, all_keys):
    record = []
    out = models.probe_backend("groq", cfg, table, route=good_route(record))
    assert list(out) == ["simples", "dia", "parrudo"]
    one = out["dia"]
    assert one["ok"] is True and one["why"] is None and one["tool_ok"] is True
    assert (one["tokens_in"], one["tokens_out"]) == (7, 2)
    assert one["model"] == "openai/gpt-oss-120b" and one["answered_by"] == "openai/gpt-oss-120b"
    assert one["effort"] is None and one["label"] == "GPT-OSS 120B" and one["checked_at"]
    assert isinstance(one["ms"], int) and isinstance(one["tool_ms"], int)
    assert len(record) == 6   # 3 modelos x (1 simples + 1 com ferramenta)
    assert all("daily_requests" not in c and "daily_tokens" not in c for c in record)
    assert all(c["key"] == "secret-groq-0123456789" and c["timeout"] == models.HTTP_TIMEOUT for c in record)
    assert [c["model"] for c in record[::2]] == [table["groq"][k]["model"] for k in ("simples", "dia", "parrudo")]


def test_probe_http_tool_not_called(cfg, table, all_keys):
    out = models.probe_backend("groq", cfg, table, route=good_route(calls_tool=False))
    assert out["dia"]["ok"] is True and out["dia"]["tool_ok"] is False
    assert out["dia"]["tool_why"] == "não chamou a ferramenta"


def test_probe_http_wrong_tool_arguments(cfg, table, all_keys):
    def route(provider, messages, **kwargs):
        if kwargs.get("tools"):
            return {"text": "", "model": "m", "usage": {},
                    "tool_calls": [{"id": "1", "name": "ler_arquivo", "arguments": {"caminho": "outro.txt"}}]}
        return {"text": "OK", "model": "m", "usage": {}}
    out = models.probe_backend("groq", cfg, table, route=route)
    assert out["dia"]["tool_ok"] is False


def test_probe_http_failure_records_reason_and_skips_tool(cfg, table, all_keys):
    calls = []

    def route(provider, messages, **kwargs):
        calls.append(kwargs["model"])
        raise backends.Unavailable("chat_http_404")
    out = models.probe_backend("groq", cfg, table, route=route)
    assert out["dia"]["ok"] is False and out["dia"]["why"].startswith("404") and out["dia"]["permanent"] is True
    assert out["dia"]["tool_ok"] is None and out["dia"]["tokens_in"] is None
    assert len(calls) == 3   # 404 não repete e não pede ferramenta


def test_probe_http_retries_once_on_transient(cfg, table, all_keys):
    seen = {"n": 0}

    def route(provider, messages, **kwargs):
        seen["n"] += 1
        if seen["n"] == 1:
            raise backends.Unavailable("chat_http_429")
        return good_route()(provider, messages, **kwargs)
    out = models.probe_backend("groq", cfg, table, route=route)
    assert out["simples"]["ok"] is True and out["simples"]["why"] is None


def test_probe_http_transient_twice_is_the_result(cfg, table, all_keys):
    def route(provider, messages, **kwargs):
        raise backends.Unavailable("chat_http_503")
    out = models.probe_backend("gemini", cfg, table, route=route)
    assert out["parrudo"]["ok"] is False and out["parrudo"]["why"].startswith("503")
    assert out["parrudo"]["permanent"] is False


def test_probe_http_unexpected_text(cfg, table, all_keys):
    def route(provider, messages, **kwargs):
        return {"text": "FFMFIN", "model": "m", "usage": {"input_tokens": 1, "output_tokens": 3}}
    out = models.probe_backend("groq", cfg, table, route=route)
    assert out["dia"]["ok"] is False and out["dia"]["why"].startswith("resposta inesperada")


@pytest.mark.parametrize("bid", ["nvidia", "openrouter"])
def test_backends_without_tools_skip_the_tool_call(cfg, table, all_keys, bid):
    record = []
    out = models.probe_backend(bid, cfg, table, route=good_route(record))
    assert all("tools" not in c for c in record) and len(record) == len(table[bid])
    for rec in out.values():
        assert rec["ok"] is True and rec["tool_ok"] is None and rec["tool_why"] == models.SKIP_NO_TOOLS


def test_paid_calls_are_short_and_api_uses_low_effort(cfg, table, all_keys):
    record = []
    models.probe_backend("api", cfg, table, route=good_route(record))
    assert {c["effort"] for c in record} == {"low"}
    assert max(c["max_output_tokens"] for c in record) <= 512
    record.clear()
    models.probe_backend("anthropic", cfg, table, route=good_route(record))
    assert [c["max_output_tokens"] for c in record[:2]] == [32, 128]
    assert all("effort" not in c for c in record)


def test_missing_key_and_disabled_backend(cfg, table):
    out = models.probe_backend("gemini", cfg, table, route=good_route())
    assert all(rec["ok"] is False and rec["why"] == "sem chave" for rec in out.values())
    off = json.loads(json.dumps(cfg))
    off["backends"]["gemini"]["enabled"] = False
    out = models.probe_backend("gemini", off, table, route=good_route())
    assert all(rec["why"] == "backend desligado" for rec in out.values())


def test_probe_backend_unknown_ids(cfg, table):
    with pytest.raises(ValueError, match="sem níveis"):
        models.probe_backend("fcc", cfg, table)


# ---------------------------------------------------------------- arquivo e CLI

def test_run_probe_merges_and_writes_file(cfg, table, all_keys, tmp_path):
    path = tmp_path / "out" / "models-probe.json"
    seen = []
    first = models.run_probe("groq", cfg, table, route=good_route(), path=path,
                             on_result=lambda b, t, r: seen.append((b, t)))
    assert seen == [("groq", "simples"), ("groq", "dia"), ("groq", "parrudo")]
    second = models.run_probe("nvidia", cfg, table, route=good_route(), path=path)
    saved = json.loads(path.read_bytes())
    assert set(saved["backends"]) == {"groq", "nvidia"} == set(second["backends"])
    assert set(first["backends"]) == {"groq"}
    assert saved["date"] == saved["generated_at"][:10]
    rec = saved["backends"]["groq"]["dia"]
    assert {"model", "effort", "ok", "why", "ms", "tokens_in", "tokens_out", "tool_ok", "checked_at"} <= set(rec)


def test_run_probe_rejects_unknown_backend(cfg, table, tmp_path):
    with pytest.raises(ValueError, match="fcc"):
        models.run_probe("fcc", cfg, table, path=tmp_path / "p.json")
    assert not (tmp_path / "p.json").exists()


def test_run_probe_all_covers_every_table_backend(cfg, table, all_keys, tmp_path, monkeypatch):
    monkeypatch.setattr(models, "_probe_cli", lambda c, bid, tier, entry: models._record(entry))
    data = models.run_probe("all", cfg, table, route=good_route(), path=tmp_path / "p.json")
    assert set(data["backends"]) == set(table)
    assert all(set(v) == set(table[k]) for k, v in data["backends"].items())


def test_format_table_and_total_cost():
    data = {"backends": {"codex": {"parrudo": {"model": "gpt-6.1-sol", "effort": "xhigh", "ok": True, "why": None,
                                               "ms": 12, "tokens_in": 5, "tokens_out": 2, "tool_ok": True,
                                               "cost_usd": 0.5},
                                   "dia": {"model": "m", "effort": None, "ok": False, "why": "404", "ms": None,
                                           "tokens_in": None, "tokens_out": None, "tool_ok": None,
                                           "cost_usd": 0.25}}}}
    text = models.format_table(data)
    assert "[xhigh]" in text and "tool=sim" in text and "FAIL" in text and "(404)" in text
    assert models.total_cost(data) == 0.75 and models.total_cost({}) is None


def test_cli_probe_command_has_no_hooks_no_mcp_and_the_model(cfg, table):
    backend = models._cli_backend("claude_code", cfg["backends"]["claude_code"], table["claude_code"]["parrudo"])
    backend.executable = lambda: ["claude"]
    chat = {"project_dir": ".", "mode": "read", "cli_session": {}}
    cmd = backend.command(chat)
    assert cmd[:2] == ["claude", "-p"] and cmd[2:4] == ["--settings", '{"disableAllHooks": true}']
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert backend.records_quota is False
    kept = models._cli_backend("claude_code", cfg["backends"]["claude_code"], table["claude_code"]["dia"],
                               switch=True)
    kept.executable = lambda: ["claude"]
    assert "--no-session-persistence" not in kept.command(chat)


def test_codex_probe_command_uses_effort_and_drops_hook_trust(cfg, table, tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_bytes(b'[hooks.state."a"]\ntrusted_hash = "sha256:abc"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    backend = models._cli_backend("codex", cfg["backends"]["codex"], table["codex"]["parrudo"])
    backend.executable = lambda: ["codex"]
    chat = {"project_dir": str(tmp_path), "mode": "read", "cli_session": {}}
    cmd = backend.command(chat)
    assert "hooks.state=" not in " ".join(cmd)
    assert cmd[cmd.index("-m") + 1] == "gpt-6.1-sol"
    assert 'model_reasoning_effort="xhigh"' in cmd and "--ignore-user-config" in cmd
    assert 'windows.sandbox="elevated"' in cmd
    plain = models._cli_backend("codex", cfg["backends"]["codex"], table["codex"]["dia"])
    plain.executable = lambda: ["codex"]
    assert not any("model_reasoning_effort" in part for part in plain.command(chat))


def test_probe_cli_records_result_from_cli_calls(cfg, table, monkeypatch):
    answers = iter([
        {"text": "OK", "ms": 5, "usage": {"input_tokens": 9, "output_tokens": 1, "list_cost_usd": 0.01},
         "tools": [], "model": "claude-haiku-5-5", "session": "s1"},
        {"text": models.SECRET, "ms": 7, "usage": {}, "tools": [{"type": "tool", "name": "Read"}],
         "model": "claude-haiku-5-5", "session": "s2"},
    ])
    monkeypatch.setattr(models, "_cli_call", lambda backend, chat, prompt: next(answers))
    monkeypatch.setattr(models._ProbeClaudeNoSession, "available", lambda self: (True, ""))
    rec = models._probe_cli(cfg["backends"]["claude_code"], "claude_code", "simples",
                            table["claude_code"]["simples"])
    assert rec["ok"] is True and rec["tool_ok"] is True and rec["cost_usd"] == 0.01
    assert (rec["ms"], rec["tool_ms"], rec["tokens_in"], rec["answered_by"]) == (5, 7, 9, "claude-haiku-5-5")


def test_probe_cli_tool_without_content_is_not_ok(cfg, table, monkeypatch):
    answers = iter([
        {"text": "OK", "ms": 5, "usage": {}, "tools": [], "model": "m", "session": "s1"},
        {"text": "não consegui", "ms": 7, "usage": {}, "tools": [{"type": "tool", "name": "Read"}],
         "model": "m", "session": "s2"},
    ])
    monkeypatch.setattr(models, "_cli_call", lambda backend, chat, prompt: next(answers))
    monkeypatch.setattr(models._ProbeClaudeNoSession, "available", lambda self: (True, ""))
    rec = models._probe_cli(cfg["backends"]["claude_code"], "claude_code", "dia", table["claude_code"]["dia"])
    assert rec["ok"] is True and rec["tool_ok"] is False and "conteúdo" in rec["tool_why"]


def test_probe_cli_unavailable_and_failed(cfg, table, monkeypatch):
    monkeypatch.setattr(models._ProbeClaudeNoSession, "available", lambda self: (False, "em pausa até 10:00"))
    rec = models._probe_cli(cfg["backends"]["claude_code"], "claude_code", "dia", table["claude_code"]["dia"])
    assert rec["ok"] is False and rec["why"] == "em pausa até 10:00"
    monkeypatch.setattr(models._ProbeClaudeNoSession, "available", lambda self: (True, ""))

    def boom(backend, chat, prompt):
        raise backends.Unavailable("quota")
    monkeypatch.setattr(models, "_cli_call", boom)
    rec = models._probe_cli(cfg["backends"]["claude_code"], "claude_code", "dia", table["claude_code"]["dia"])
    assert rec["ok"] is False and rec["why"] == "sem cota"


def test_codex_session_models_reads_turn_context(tmp_path):
    day = tmp_path / "sessions" / "2026" / "11" / "12"
    day.mkdir(parents=True)
    lines = [{"type": "session_meta", "payload": {}},
             {"type": "turn_context", "payload": {"model": "gpt-6-luna"}},
             {"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "xhigh"}}]
    (day / "rollout-2026-abc-THREAD1.jsonl").write_bytes(
        ("\n".join(json.dumps(x) for x in lines) + "\nnão é json\n").encode())
    assert models.codex_session_models("THREAD1", home=tmp_path) == ["gpt-6-luna", "gpt-6.1-sol"]
    assert models.codex_session_models("OUTRA", home=tmp_path) == []


def test_probe_switch_remembers(cfg, table, monkeypatch):
    sessions = []

    def fake_call(backend, chat, prompt):
        sessions.append((backend.model, dict(chat["cli_session"]), prompt))
        text = "OK" if prompt == models.SWITCH_REMEMBER else "ABACAXI-42"
        return {"text": text, "ms": 1, "usage": {}, "tools": [], "model": backend.model, "session": "S"}
    monkeypatch.setattr(models, "_cli_call", fake_call)
    monkeypatch.setattr(models._ProbeClaude, "available", lambda self: (True, ""))
    result = models.probe_switch("claude_code", cfg, table["claude_code"]["simples"], table["claude_code"]["dia"])
    assert result["remembered"] is True and result["same_session"] is True
    assert sessions[1][0] == "claude-sonnet-5-5" and sessions[1][1] == {"claude": "S"}


def test_probe_switch_refused_is_recorded(cfg, table, monkeypatch):
    def fake_call(backend, chat, prompt):
        if chat["cli_session"]:
            raise RuntimeError("codex terminou sem resultado (exit=1): modelo não aceito")
        return {"text": "OK", "ms": 1, "usage": {}, "tools": [], "model": "m", "session": "T"}
    monkeypatch.setattr(models, "_cli_call", fake_call)
    monkeypatch.setattr(models._ProbeCodex, "available", lambda self: (True, ""))
    result = models.probe_switch("codex", cfg, table["codex"]["simples"], table["codex"]["dia"])
    assert result["remembered"] is False and "modelo não aceito" in result["why"]


# ---------------------------------------------------------------- linha de comando

def test_cli_models_lists_table_without_probe(capsys):
    assert main(["models"]) == 0
    out = capsys.readouterr().out
    assert "claude_code" in out and "claude-opus-5-5" in out and "gpt-6.1-sol [xhigh]" in out
    assert "nao medido" in out


def test_cli_models_unknown_backend_is_usage_error(capsys):
    assert main(["models", "--probe", "fcc"]) == 2
    assert "sem níveis" in capsys.readouterr().err


def test_cli_models_probe_prints_table_and_warns_on_paid(all_keys, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(models.backends_mod.layer, "chat_route", good_route())
    assert main(["models", "--probe", "anthropic"]) == 0
    captured = capsys.readouterr()
    assert "PAGAS" in captured.err and "anthropic" in captured.err
    assert "claude-fable-5-2" in captured.out and "tool=sim" in captured.out
    saved = json.loads((tmp_path / "data" / "models-probe.json").read_bytes())
    assert set(saved["backends"]) == {"anthropic"}
    assert main(["models"]) == 0
    assert "ok" in capsys.readouterr().out


# ---------------------------------------------------------------- permanente x passageira

GEMINI_DAILY = ("* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
                "limit: 20, model: gemini-3.6-flash, description: Generate content requests per day limit exceeded "
                "on Free Tier.\nPlease retry in 4h6m44.035572179s.")
GEMINI_ZERO = ("* Quota exceeded for metric: x/generate_content_free_tier_input_token_count, limit: 0, "
               "model: gemini-3.1-pro, description: input tokens per day limit exceeded on Free Tier.\n"
               "* ..., limit: 0, model: gemini-3.1-pro, description: requests per minute limit exceeded.\n"
               "Please retry in 4h19m16.2s.")
OPENROUTER_UPSTREAM = '{"error":{"metadata":{"raw":"google/gemma-4-31b-it:free is temporarily rate-limited upstream."}}}'


def _classify(reason, body=None):
    from datetime import datetime
    return models.classify_failure(backends.Unavailable(reason), body, now=datetime(2026, 11, 12, 0, 50).astimezone())


def test_classify_429_free_quota_zero_is_permanent():
    why, permanent = _classify("chat_http_429", GEMINI_ZERO)
    assert (why, permanent) == ("sem cota grátis (limite 0)", True)


def test_classify_429_daily_cap_is_transient_and_says_when_it_returns():
    why, permanent = _classify("chat_http_429", GEMINI_DAILY)
    assert permanent is False
    assert why == "teto diário do plano grátis (20/dia) — volta ~04:56"


def test_classify_429_per_minute_and_upstream_and_unknown_are_transient():
    assert _classify("chat_http_429", "requests per minute limit exceeded, limit: 5")[1] is False
    assert _classify("chat_http_429", OPENROUTER_UPSTREAM) == ("limite temporário do provedor a montante", False)
    why, permanent = _classify("chat_http_429", "")
    assert permanent is False and why.startswith("429")


@pytest.mark.parametrize("reason, permanent", [
    ("chat_http_404", True), ("chat_http_401", True), ("chat_http_403", True), ("paid_http_403", True),
    ("paid_model_without_token_budget", True),
    ("chat_http_503", False), ("chat_http_502", False), ("chat_http_529", False), ("chat_network", False),
    ("quota", False), ("chat_incomplete", False),
])
def test_classify_by_code(reason, permanent):
    assert _classify(reason)[1] is permanent


def test_classify_gpt_pro_reason_text():
    assert _classify("paid_model_without_token_budget")[0] == "fora dos grupos de gasto do ai_fallback (decisão dele)"


def test_classify_runtime_error_http_400_is_permanent():
    why, permanent = models.classify_failure(RuntimeError("Provedor x HTTP 400; verificar configuração"))
    assert permanent is True and why.startswith("400")


def test_probe_http_429_reads_body_to_classify(cfg, table, all_keys, monkeypatch):
    bodies = {"gemini-3.6-flash": GEMINI_DAILY, "gemini-pro-latest": GEMINI_ZERO}
    monkeypatch.setattr(models, "_error_body", lambda backend, entry: bodies.get(entry["model"], ""))

    def route(provider, messages, **kwargs):
        if kwargs["model"] in bodies:
            raise backends.Unavailable("chat_http_429")
        return good_route()(provider, messages, **kwargs)
    out = models.probe_backend("gemini", cfg, table, route=route)
    assert out["dia"]["permanent"] is False and out["dia"]["why"].startswith("teto diário do plano grátis (20/dia)")
    assert out["inteligente"]["permanent"] is True and out["inteligente"]["why"] == "sem cota grátis (limite 0)"
    assert out["simples"]["ok"] is True and out["simples"]["permanent"] is None


def test_every_record_has_permanent_null_when_ok_and_bool_when_failed(cfg, table):
    out = models.probe_backend("gemini", cfg, table, route=good_route())   # sem chave
    assert all(r["permanent"] is True for r in out.values())
    assert models._record(table["groq"]["dia"])["permanent"] is None


def test_probe_file_is_utf8_with_accents(cfg, table, tmp_path):
    path = tmp_path / "p.json"
    models.run_probe("gemini", cfg, table, route=good_route(), path=path)   # "sem chave" não tem acento
    data = models.load_probe(path)
    data["backends"]["gemini"]["dia"]["why"] = "teto diário — volta ~04:56 (decisão)"
    models.save_probe(data, path)
    raw = path.read_bytes()
    assert "teto diário — volta".encode("utf-8") in raw and b"\\u00" not in raw
    raw.decode("utf-8")
