"""Story 10.2 — nível de modelo por chat: resolução nível -> modelo (com fallback e nível ausente), `PATCH tier`,
`GET /api/models`, a troca no meio da conversa nas CLIs e nos backends HTTP. Sem rede e sem CLI de verdade."""
import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

from cockpit import backends, chain, chats, cli_backends, commands, logsetup, models, server
from cockpit import config as cfgmod
from cockpit.backends import Unavailable

PORT = 5399


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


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
    return secrets


def rec(table, bid, tier, ok=True, why=None, permanent=None, **extra):
    entry = table[bid][tier]
    return {"model": entry["model"], "effort": entry.get("effort"), "label": entry["label"], "ok": ok,
            "why": why, "permanent": permanent, "checked_at": "2026-11-12T10:00:00-03:00", **extra}


@pytest.fixture
def probe(table):
    """A medição de 12/11: o que a 10.1 achou de cinza (api.inteligente, gemini.inteligente, nvidia.dia/parrudo)
    e de falha passageira (gemini.parrudo)."""
    return {"date": "2026-11-12", "backends": {
        "api": {"inteligente": rec(table, "api", "inteligente", False, "fora dos grupos de gasto", True),
                "parrudo": rec(table, "api", "parrudo")},
        "gemini": {"inteligente": rec(table, "gemini", "inteligente", False, "sem cota grátis (limite 0)", True),
                   "parrudo": rec(table, "gemini", "parrudo", False, "rede ou tempo esgotado", False)},
        "nvidia": {"dia": rec(table, "nvidia", "dia", False, "404 modelo não encontrado para esta conta", True),
                   "parrudo": rec(table, "nvidia", "parrudo", False, "404 modelo não encontrado para esta conta", True),
                   "simples": rec(table, "nvidia", "simples")},
        "claude_code": {"parrudo": rec(table, "claude_code", "parrudo")},
    }}


# ---------------------------------------------------------------- tier_options

def test_options_are_the_four_tiers_in_order_with_the_probe_result(table, probe):
    rows = models.tier_options("gemini", table, probe)
    assert [r["tier"] for r in rows] == ["simples", "dia", "parrudo", "inteligente"]
    simples, dia, parrudo, inteligente = rows
    assert simples["ok"] is None and simples["selectable"] is True and simples["why"] is None   # não medido
    assert parrudo["ok"] is False and parrudo["permanent"] is False and parrudo["selectable"] is True
    assert parrudo["why"] == "rede ou tempo esgotado" and parrudo["checked_at"] == "2026-11-12T10:00:00-03:00"
    assert inteligente["permanent"] is True and inteligente["selectable"] is False
    assert inteligente["why"] == "sem cota grátis (limite 0)"
    assert set(inteligente) >= {"tier", "model", "effort", "label", "ok", "why"}


def test_known_grey_models_of_today_are_not_selectable(table, probe):
    grey = {(bid, r["tier"]) for bid in table for r in models.tier_options(bid, table, probe) if not r["selectable"]}
    assert grey == {("api", "inteligente"), ("gemini", "inteligente"), ("nvidia", "dia"), ("nvidia", "parrudo")}


def test_a_probe_for_another_model_counts_as_not_measured(table, probe):
    probe["backends"]["nvidia"]["dia"]["model"] = "outro-modelo"   # a tabela mudou depois da medição
    row = next(r for r in models.tier_options("nvidia", table, probe) if r["tier"] == "dia")
    assert row["ok"] is None and row["selectable"] is True and row["why"] is None


def test_fcc_and_unknown_backends_have_no_tiers(table, probe):
    assert models.tier_options("fcc", table, probe) == []
    assert models.tier_options("claude_code_fcc", table, probe) == []
    assert models.tier_options("nao-existe", table, probe) == []


def test_missing_probe_file_and_broken_table_do_not_break(table, monkeypatch):
    rows = models.tier_options("claude_code", table, {})
    assert all(r["ok"] is None and r["selectable"] for r in rows)
    monkeypatch.setattr(models, "load_models", lambda *a, **k: (_ for _ in ()).throw(models.ModelsError("ruim")))
    assert models.all_tier_options(probe={}) == {}
    assert models.resolve_tier("claude_code", "parrudo", probe={}) is None   # tabela ilegível = padrão do ⚙


def test_all_tier_options_covers_the_table_and_leaves_fcc_out(table, probe):
    out = models.all_tier_options(table, probe)
    assert set(out) == set(table) and "fcc" not in out
    assert [r["tier"] for r in out["groq"]] == ["simples", "dia", "parrudo"]


# ---------------------------------------------------------------- resolve_tier

def test_resolve_exact_tier(table, probe):
    got = models.resolve_tier("claude_code", "parrudo", None, table, probe)
    assert got == {"tier": "parrudo", "model": "claude-opus-5-5", "effort": None, "label": "Opus 5.5",
                   "asked": "parrudo", "stepped": False}


def test_resolve_without_tier_or_with_an_unknown_one_is_the_default(table, probe):
    for value in (None, "", "gigante", 3):
        assert models.resolve_tier("claude_code", value, None, table, probe) is None


def test_resolve_codex_parrudo_carries_the_effort(table, probe):
    got = models.resolve_tier("codex", "parrudo", None, table, probe)
    assert (got["model"], got["effort"]) == ("gpt-6.1-sol", "xhigh")
    assert models.resolve_tier("codex", "dia", None, table, probe)["effort"] is None


def test_resolve_chat_effort_only_counts_for_codex_and_openai(table, probe):
    assert models.resolve_tier("codex", "dia", "low", table, probe)["effort"] == "low"
    assert models.resolve_tier("api", "dia", "high", table, probe)["effort"] == "high"
    assert models.resolve_tier("claude_code", "dia", "high", table, probe)["effort"] is None
    assert models.resolve_tier("groq", "dia", "high", table, probe)["effort"] is None


def test_resolve_missing_tier_steps_down(table, probe):
    got = models.resolve_tier("groq", "inteligente", None, table, probe)   # Groq só tem 3 modelos
    assert (got["tier"], got["model"], got["asked"], got["stepped"]) == ("parrudo", "qwen/qwen3.8-27b", "inteligente", True)


def test_resolve_grey_tier_steps_down_but_passing_failure_is_used(table, probe):
    assert models.resolve_tier("gemini", "inteligente", None, table, probe)["tier"] == "parrudo"   # cinza -> desce
    kept = models.resolve_tier("gemini", "parrudo", None, table, probe)                            # passageira -> vale
    assert kept["tier"] == "parrudo" and kept["stepped"] is False
    api = models.resolve_tier("api", "inteligente", None, table, probe)
    assert (api["tier"], api["model"]) == ("parrudo", "gpt-5.6-sol")


def test_resolve_steps_down_over_several_grey_tiers(table, probe):
    got = models.resolve_tier("nvidia", "parrudo", None, table, probe)   # parrudo e dia cinza -> simples
    assert (got["tier"], got["stepped"]) == ("simples", True)


def test_resolve_nothing_below_is_the_default(table, probe):
    probe["backends"]["nvidia"]["simples"] = rec(table, "nvidia", "simples", False, "404", True)
    assert models.resolve_tier("nvidia", "parrudo", None, table, probe) is None
    assert models.resolve_tier("nvidia", "simples", None, table, probe) is None


def test_resolve_never_steps_up(table, probe):
    probe["backends"]["claude_code"]["simples"] = rec(table, "claude_code", "simples", False, "404", True)
    assert models.resolve_tier("claude_code", "simples", None, table, probe) is None   # não "sobe" para dia


# ---------------------------------------------------------------- backend com outro modelo

def test_with_model_clones_without_touching_the_original(cfg):
    original = backends.make_backend("groq", cfg["backends"]["groq"])
    before = dict(original.cfg)
    clone = original.with_model("openai/gpt-oss-20b")
    assert clone.model == "openai/gpt-oss-20b" and original.model == before["model"] and original.cfg == before
    assert clone.id == original.id and clone.enabled == original.enabled


def test_http_request_uses_the_tier_model(cfg, all_keys):
    groq = backends.make_backend("groq", cfg["backends"]["groq"]).with_model("openai/gpt-oss-20b")
    _history, kwargs = groq.request({"messages": []}, "oi")
    assert kwargs["model"] == "openai/gpt-oss-20b" and "effort" not in kwargs


def test_openai_backend_sends_effort_only_when_the_tier_has_one(cfg, all_keys):
    api = backends.make_backend("api", cfg["backends"]["api"])
    assert "effort" not in api.request({"messages": []}, "oi")[1]
    _history, kwargs = api.with_model("gpt-5.6-sol", "high").request({"messages": []}, "oi")
    assert kwargs["model"] == "gpt-5.6-sol" and kwargs["effort"] == "high"


FAKE_CLAUDE = str(Path(__file__).resolve().parent / "fake_claude.py")
FAKE_CODEX = str(Path(__file__).resolve().parent / "fake_codex.py")


def test_claude_code_switches_model_on_resume(cfg, tmp_path):
    original = cli_backends.ClaudeCodeBackend("claude_code", dict(cfg["backends"]["claude_code"]))
    original.executable = lambda: [sys.executable, FAKE_CLAUDE]
    chat = {"id": "c1", "project_dir": str(tmp_path), "mode": "read", "cli_session": {"claude": "sess-1"}}
    cmd = original.with_model("claude-haiku-5-5").command(chat)
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5-5"
    assert cmd[cmd.index("--resume") + 1] == "sess-1"          # a MESMA sessão segue com o modelo novo
    again = original.with_model("claude-opus-5-5").command(chat)
    assert again[again.index("--model") + 1] == "claude-opus-5-5" and again[again.index("--resume") + 1] == "sess-1"


def test_codex_switches_model_and_effort_on_resume(cfg, tmp_path):
    original = cli_backends.CodexBackend("codex", dict(cfg["backends"]["codex"]))
    original.executable = lambda: [sys.executable, FAKE_CODEX]
    chat = {"id": "c1", "project_dir": str(tmp_path), "mode": "read", "cli_session": {"codex": "thr-1"}}
    cmd = original.with_model("gpt-6.1-sol", "xhigh").command(chat)
    assert cmd[2:4] == ["exec", "resume"]
    assert cmd[cmd.index("-m") + 1] == "gpt-6.1-sol"
    assert 'model_reasoning_effort="xhigh"' in cmd and cmd[-2:] == ["thr-1", "-"]
    plain = original.with_model("gpt-6-luna", None).command(chat)
    assert plain[plain.index("-m") + 1] == "gpt-6-luna" and not any("model_reasoning_effort" in a for a in plain)


def test_codex_reports_the_model_the_session_file_says(cfg, tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    day = home / "sessions" / "2026" / "11" / "12"
    day.mkdir(parents=True)
    (day / "rollout-2026-11-12T10-00-00-thr-9.jsonl").write_bytes(
        (json.dumps({"type": "turn_context", "payload": {"model": "gpt-6-luna"}}) + "\n"
         + json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}) + "\n").encode("utf-8"))
    monkeypatch.setenv("CODEX_HOME", str(home))
    codex = cli_backends.CodexBackend("codex", dict(cfg["backends"]["codex"])).with_model("gpt-6-astra")
    assert codex.answered_model("thr-9") == "gpt-6.1-sol"      # o que RESPONDEU, não o pedido
    assert codex.answered_model("thr-sem-arquivo") == "gpt-6-astra"   # sem arquivo, vale o pedido
    assert codex.answered_model(None) == "gpt-6-astra"


# ---------------------------------------------------------------- cadeia: nível, fallback e faixa de troca

class Fake(backends.Backend):
    """Backend real (available/enabled/paid) que anota com que modelo/esforço foi chamado."""

    def __init__(self, backend_id, cfg_, log):
        super().__init__(backend_id, cfg_)
        self.script = None
        self.log = log

    def send(self, chat, text, system=None):
        self.log.append((self.id, self.model, self.cfg.get("reasoning_effort")))
        if isinstance(self.script, BaseException):
            raise self.script
        answer = f"ok de {self.id}"
        yield {"type": "delta", "text": answer}
        yield {"type": "done", "text": answer, "model": self.model,
               "usage": {"input_tokens": 1, "output_tokens": 1}, "backend": self.id}


@pytest.fixture
def world(cfg, all_keys, probe, monkeypatch):
    monkeypatch.setattr(models, "load_probe", lambda path=None: probe)
    log = []
    return {bid: Fake(bid, c, log) for bid, c in cfg["backends"].items()}, log


def run(cid, fakes, cfg, text="oi"):
    return [e for e in chain.run(cid, text, config=cfg, backends=fakes) if e["type"] != "status"]


def test_chat_tier_picks_the_tier_model_and_the_chat_keeps_what_answered(cfg, world):
    fakes, log = world
    cid = chats.new_chat("groq", fakes["groq"].model, tier="simples")["id"]
    events = run(cid, fakes, cfg)
    assert log == [("groq", "openai/gpt-oss-20b", None)]
    done = events[-1]
    assert done["type"] == "done" and done["model"] == "openai/gpt-oss-20b" and done["tier"] == "simples"
    assert chats.load(cid)["model"] == "openai/gpt-oss-20b"
    assert fakes["groq"].model == cfg["backends"]["groq"]["model"]   # o ⚙ não mudou


def test_changing_the_tier_between_messages_changes_the_model_of_the_next_call(cfg, world):
    fakes, log = world
    cid = chats.new_chat("groq", fakes["groq"].model, tier="simples")["id"]
    run(cid, fakes, cfg)
    chats.set_fields(cid, tier="parrudo")
    done = run(cid, fakes, cfg)[-1]
    assert [m for _, m, _ in log] == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    assert done["model"] == "qwen/qwen3.8-27b"
    assert [m["model"] for m in chats.load(cid)["messages"] if m["role"] == "assistant"] == [m for _, m, _ in log]


def test_chat_without_tier_keeps_the_default_model_and_the_old_shape(cfg, world):
    fakes, log = world
    chat = chats.new_chat("groq", fakes["groq"].model)
    assert chat["tier"] is None and chat["effort"] is None
    path = chats._path(chat["id"])
    old = json.loads(path.read_bytes().decode("utf-8"))
    old.pop("tier"), old.pop("effort")      # chat gravado antes do Épico 10
    path.write_bytes(json.dumps(old).encode("utf-8"))
    done = run(chat["id"], fakes, cfg)[-1]
    assert log == [("groq", cfg["backends"]["groq"]["model"], None)]
    assert done["tier"] is None and chats.load(chat["id"]).get("tier") is None


def test_fallback_carries_the_tier_and_the_banner_names_the_model_that_entered(cfg, world):
    fakes, log = world
    fakes["gemini"].script = Unavailable("quota")
    cid = chats.new_chat("gemini", fakes["gemini"].model, tier="parrudo")["id"]
    events = run(cid, fakes, cfg)
    kinds = [e["type"] for e in events]
    assert kinds == ["fallback", "delta", "done"]
    fb = events[0]
    # gemini.parrudo = falha passageira: ainda é tentado com o modelo do nível; cai para o próximo (nvidia), cujo parrudo é cinza
    assert log[0] == ("gemini", "gemini-3.8-flash", None)
    assert fb["from"] == "gemini" and fb["to"] == "nvidia" and fb["tier"] == "simples"
    assert fb["model"] == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert log[1] == ("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", None)
    stored = chats.load(cid)["events"][0]
    assert stored["type"] == "fallback" and stored["model"] == fb["model"]
    assert chats.load(cid)["backend"] == "nvidia" and chats.load(cid)["model"] == fb["model"]
    assert events[-1]["switched"] is True and events[-1]["tier"] == "simples"


def test_fallback_to_a_backend_with_the_same_tier_uses_that_model(cfg, world):
    fakes, log = world
    fakes["nvidia"].script = Unavailable("quota")
    fakes["gemini"].script = Unavailable("quota")
    cid = chats.new_chat("gemini", fakes["gemini"].model, tier="dia")["id"]
    events = run(cid, fakes, cfg)
    assert [bid for bid, _, _ in log] == ["gemini", "nvidia", "groq"]
    assert log[2][1] == "openai/gpt-oss-120b"                     # groq.dia
    entered = [e for e in events if e["type"] == "fallback"][-1]
    assert (entered["to"], entered["tier"], entered["model"]) == ("groq", "dia", "openai/gpt-oss-120b")


def test_fallback_backend_without_the_tier_uses_the_nearest_one_below(cfg, world):
    fakes, log = world
    fakes["gemini"].script = Unavailable("quota")
    fakes["nvidia"].script = Unavailable("quota")
    cid = chats.new_chat("gemini", fakes["gemini"].model, tier="inteligente")["id"]
    events = run(cid, fakes, cfg)
    # gemini.inteligente cinza -> parrudo (passageiro, tentado); nvidia.inteligente existe (nemotron ultra); groq não tem -> parrudo
    assert [m for _, m, _ in log] == ["gemini-3.8-flash", "nvidia/nemotron-3-ultra-550b-a55b", "qwen/qwen3.8-27b"]
    entered = [e for e in events if e["type"] == "fallback"][-1]
    assert (entered["to"], entered["tier"], entered["model"]) == ("groq", "parrudo", "qwen/qwen3.8-27b")


def test_tier_does_not_unlock_paid_backends(cfg, world):
    fakes, log = world
    cid = chats.new_chat("anthropic", fakes["anthropic"].model, paid=False, tier="parrudo")["id"]
    events = run(cid, fakes, cfg)
    assert events[0]["type"] == "fallback" and events[0]["from"] == "anthropic"   # pago desligado continua valendo
    assert "anthropic" not in [bid for bid, _, _ in log]


def test_paid_backend_with_the_flag_on_uses_its_tier(cfg, world):
    fakes, log = world
    cid = chats.new_chat("anthropic", fakes["anthropic"].model, paid=True, tier="parrudo")["id"]
    run(cid, fakes, cfg)
    assert log == [("anthropic", "claude-opus-5-5", None)]


def test_codex_tier_goes_to_the_backend_with_its_effort(cfg, world):
    fakes, log = world
    cid = chats.new_chat("api", fakes["api"].model, paid=True, tier="inteligente")["id"]   # cinza -> parrudo
    run(cid, fakes, cfg)
    assert log == [("api", "gpt-5.6-sol", None)]


def test_chat_effort_reaches_openai(cfg, world):
    fakes, log = world
    cid = chats.new_chat("api", fakes["api"].model, paid=True, tier="dia", effort="high")["id"]
    run(cid, fakes, cfg)
    assert log == [("api", "gpt-5.6-terra", "high")]


def test_backend_not_in_the_table_ignores_the_tier(cfg, world):
    fakes, log = world
    fcc = Fake("claude_code_fcc", {"kind": "http", "enabled": True, "model": "fcc-model"}, log)
    picked_backend, picked = chain.apply_tier(fcc, {"tier": "parrudo"})
    assert picked is None and picked_backend is fcc


# ---------------------------------------------------------------- chats.py

def test_chat_validators_for_tier_and_effort():
    chat = chats.new_chat("groq", "m", tier="dia", effort="low")
    assert chat["tier"] == "dia" and chat["effort"] == "low"
    assert chats.set_fields(chat["id"], tier=None, effort=None)["tier"] is None
    for bad in ("gigante", 3, ""):
        with pytest.raises(ValueError):
            chats.set_fields(chat["id"], tier=bad)
    for bad in (3, "", "   ", "x" * 41):
        with pytest.raises(ValueError):
            chats.set_fields(chat["id"], effort=bad)
    with pytest.raises(ValueError):
        chats.new_chat("groq", "m", tier="gigante")


def test_clear_archive_keeps_the_tier(cfg):
    chat = chats.new_chat("groq", "m", tier="parrudo")
    copy = chats.load(commands._archive(chat, "clear"))
    assert copy["tier"] == "parrudo"


def test_model_command_text_points_to_the_selector():
    desc = dict(commands.COCKPIT_COMMANDS)["model"]
    assert "nível" in desc and "⚙" not in desc


# ---------------------------------------------------------------- HTTP: GET /api/models e PATCH tier

@pytest.fixture
def srv(cfg, all_keys, probe, monkeypatch, tmp_path):
    monkeypatch.setattr(models, "load_probe", lambda path=None: probe)
    web = tmp_path / "web"
    web.mkdir()
    logsetup.setup_logging()
    httpd = server.make_server(PORT, config=cfg, backends=None, web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def jcall(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    try:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json", "Content-Length": str(len(data))} if data is not None else {}
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def test_get_models_returns_the_tiers_of_each_backend_with_the_probe(srv):
    status, body = jcall("GET", "/api/models")
    assert status == 200
    assert "fcc" not in body and "claude_code_fcc" not in body
    assert [r["tier"] for r in body["claude_code"]] == ["simples", "dia", "parrudo", "inteligente"]
    opus = body["claude_code"][2]
    assert (opus["model"], opus["label"], opus["ok"], opus["why"]) == ("claude-opus-5-5", "Opus 5.5", True, None)
    api = body["api"][3]
    assert api["selectable"] is False and api["ok"] is False and api["why"] == "fora dos grupos de gasto"
    assert body["codex"][2]["effort"] == "xhigh"
    assert [r["tier"] for r in body["groq"]] == ["simples", "dia", "parrudo"]


def test_get_models_rejects_other_methods(srv):
    status, _ = jcall("POST", "/api/models", {})
    assert status == 405


def test_patch_tier_sets_and_clears(srv):
    chat = chats.new_chat("groq", "m")
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"tier": "parrudo"})
    assert status == 200 and body["tier"] == "parrudo" and chats.load(chat["id"])["tier"] == "parrudo"
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"tier": None})
    assert status == 200 and body["tier"] is None


def test_patch_tier_rejects_unknown_value(srv):
    chat = chats.new_chat("groq", "m")
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"tier": "gigante"})
    assert status == 400 and "tier" in body["error"]
    assert chats.load(chat["id"])["tier"] is None


def test_patch_tier_grey_for_the_backend_is_refused_with_the_reason(srv):
    chat = chats.new_chat("gemini", "m")
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"tier": "inteligente"})
    assert status == 400 and "sem cota grátis" in body["error"] and "gemini" in body["error"]
    assert chats.load(chat["id"])["tier"] is None
    status, _ = jcall("PATCH", f"/api/chats/{chat['id']}", {"tier": "parrudo"})   # falha passageira: selecionável
    assert status == 200


def test_patch_tier_checks_the_backend_being_set_in_the_same_request(srv):
    chat = chats.new_chat("groq", "m")
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"backend": "nvidia", "tier": "dia"})
    assert status == 400 and "404 modelo não encontrado" in body["error"]
    status, _ = jcall("PATCH", f"/api/chats/{chat['id']}", {"backend": "nvidia", "tier": "simples"})
    assert status == 200


def test_patch_effort_and_unknown_field(srv):
    chat = chats.new_chat("api", "m")
    status, body = jcall("PATCH", f"/api/chats/{chat['id']}", {"effort": "high"})
    assert status == 200 and body["effort"] == "high"
    status, _ = jcall("PATCH", f"/api/chats/{chat['id']}", {"effort": ""})
    assert status == 400


def test_post_chat_accepts_tier_and_effort(srv):
    status, chat = jcall("POST", "/api/chats", {"backend": "groq", "tier": "parrudo"})
    assert status == 201 and chat["tier"] == "parrudo" and chat["effort"] is None
    status, chat = jcall("POST", "/api/chats", {"backend": "groq"})
    assert status == 201 and chat["tier"] is None
    status, _ = jcall("POST", "/api/chats", {"backend": "groq", "tier": "gigante"})
    assert status == 400
