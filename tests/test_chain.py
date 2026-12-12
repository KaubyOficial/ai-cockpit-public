import time

import pytest

from cockpit import backends, chain, chats, config as cfgmod
from cockpit.backends import Unavailable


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
    for backend_id, cfg_ in cfgmod.load_config()["backends"].items():
        if "key_file" not in cfg_:
            continue  # backend de CLI: login de assinatura, sem arquivo de chave
        (secrets / cfg_["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())
    return secrets


class Fake(backends.Backend):
    """Backend real (available/enabled/paid reais) com `send` roteirizado."""

    def __init__(self, backend_id, cfg_, log):
        super().__init__(backend_id, cfg_)
        self.script = None    # None = responde "ok de <id>"; exceção = levanta; texto = responde isso
        self.partial = None   # texto de delta antes de falhar
        self.log = log

    def send(self, chat, text, system=None):
        self.log.append((self.id, backends.history_of(chat, text)))
        if self.partial:
            yield {"type": "delta", "text": self.partial}
        if isinstance(self.script, BaseException):
            raise self.script
        answer = self.script if self.script is not None else f"ok de {self.id}"
        yield {"type": "delta", "text": answer}
        yield {"type": "done", "text": answer, "model": f"m-{self.id}",
               "usage": {"input_tokens": 7, "output_tokens": 2}, "backend": self.id}


@pytest.fixture
def world(cfg, all_keys):
    log = []
    fakes = {bid: Fake(bid, c, log) for bid, c in cfg["backends"].items()}
    return fakes, log


def new(fakes, backend="gemini", paid=False):
    return chats.new_chat(backend, fakes[backend].model, paid=paid)["id"]


def go(cid, fakes, cfg, text="oi"):
    # o evento `status` (Story 9.4) tem testes próprios em test_status_events.py
    return [e for e in chain.run(cid, text, config=cfg, backends=fakes) if e["type"] != "status"]


def types(events):
    return [e["type"] for e in events]


def test_chain_order_chosen_first_without_repeat(cfg, world):
    fakes, _ = world
    ids, skipped = chain.chain_for({"backend": "groq", "paid": False}, cfg, fakes)
    assert [i for i, _ in ids] == ["groq", "gemini", "nvidia", "openrouter"]
    assert skipped == [("anthropic", "pago desligado"), ("api", "pago desligado")]


def test_chain_chosen_outside_order_goes_first(cfg, world):
    fakes, _ = world
    cfg["order"] = ["gemini"]
    ids, _ = chain.chain_for({"backend": "groq", "paid": False}, cfg, fakes)
    assert [i for i, _ in ids] == ["groq", "gemini"]


def test_paid_true_includes_paid(cfg, world):
    fakes, _ = world
    ids, skipped = chain.chain_for({"backend": "gemini", "paid": True}, cfg, fakes)
    assert [i for i, _ in ids] == ["gemini", "nvidia", "groq", "openrouter", "anthropic", "api"]
    assert skipped == []


def test_skips_disabled_nokey_and_pause(cfg, world, home):
    fakes, _ = world
    fakes["nvidia"].cfg["enabled"] = False
    (home / ".secrets" / "groq.key").unlink()
    backends.layer.set_cooldown("openrouter", 600)
    ids, skipped = chain.chain_for({"backend": "gemini", "paid": False}, cfg, fakes)
    assert [i for i, _ in ids] == ["gemini"]
    got = dict(skipped)
    assert got["nvidia"] == "desligado" and got["groq"] == "sem chave"
    assert got["openrouter"].startswith("em pausa até ")


def test_unknown_backend_skipped(cfg, world):
    fakes, _ = world
    ids, skipped = chain.chain_for({"backend": "claude-code", "paid": False}, cfg, fakes)
    assert ("claude-code", "backend desconhecido") in skipped and ids[0][0] == "gemini"


def test_success_records_messages_and_no_fallback(cfg, world):
    fakes, log = world
    cid = new(fakes)
    events = go(cid, fakes, cfg, "olá")
    assert types(events) == ["delta", "done"]
    assert events[-1]["backend"] == "gemini" and events[-1]["switched"] is False
    chat = chats.load(cid)
    assert [m["role"] for m in chat["messages"]] == ["user", "assistant"]
    assert chat["messages"][1]["tokens"] == {"input": 7, "output": 2}
    assert chat["messages"][1]["backend"] == "gemini" and chat["events"] == []
    assert log == [("gemini", [{"role": "user", "content": "olá"}])]


def test_unavailable_pauses_switches_and_keeps_history(cfg, world):
    fakes, log = world
    cid = new(fakes)
    chats.append_message(cid, "user", "antes", backend="gemini", model="m")
    chats.append_message(cid, "assistant", "resp", backend="gemini", model="m")
    fakes["gemini"].script = Unavailable("quota")
    events = go(cid, fakes, cfg, "agora")
    assert types(events) == ["fallback", "delta", "done"]
    assert events[0] == {"type": "fallback", "from": "gemini", "to": "nvidia", "reason": "quota",
                             "model": fakes["nvidia"].model, "tier": None}
    assert backends.layer.cooldown_until("gemini")
    hist = [{"role": "user", "content": "antes"}, {"role": "assistant", "content": "resp"},
            {"role": "user", "content": "agora"}]
    assert log == [("gemini", hist), ("nvidia", hist)]
    chat = chats.load(cid)
    assert [m["content"] for m in chat["messages"]] == ["antes", "resp", "agora", "ok de nvidia"]
    assert chat["events"][0]["type"] == "fallback" and chat["events"][0]["to"] == "nvidia"
    assert chat["backend"] == "nvidia" and chat["model"] == "m-nvidia"
    assert events[-1]["switched"] is True


def test_availability_text_and_timeout_switch(cfg, world):
    fakes, _ = world
    fakes["gemini"].script = RuntimeError("HTTP 429 too many requests")
    fakes["nvidia"].script = TimeoutError("timed out")
    events = go(new(fakes), fakes, cfg)
    assert [e["to"] for e in events if e["type"] == "fallback"] == ["nvidia", "groq"]
    assert backends.layer.cooldown_until("gemini") and backends.layer.cooldown_until("nvidia")
    assert events[-1]["backend"] == "groq"


@pytest.mark.parametrize("reason", ["anthropic_refusal", "anthropic_incomplete",
                                    "anthropic_http_413", "request_too_large"])
def test_per_request_switches_without_pause(cfg, world, reason):
    fakes, _ = world
    fakes["gemini"].script = Unavailable(reason)
    events = go(new(fakes), fakes, cfg)
    assert events[0]["type"] == "fallback" and events[0]["reason"] == reason
    assert backends.layer.cooldown_until("gemini") is None


def test_api_failure_switches_never_pauses(cfg, world):
    fakes, _ = world
    fakes["api"].script = Unavailable("quota")
    cid = new(fakes, "api", paid=True)
    events = go(cid, fakes, cfg)
    assert backends.layer.cooldown_until("api") is None
    assert events[0]["from"] == "api" and events[-1]["backend"] == "gemini"


def test_config_error_400_stops_without_switch(cfg, world):
    fakes, log = world
    fakes["gemini"].script = RuntimeError("gemini HTTP 400: bad request")
    cid = new(fakes)
    events = go(cid, fakes, cfg)
    assert types(events) == ["error"] and "400" in events[0]["message"]
    assert [b for b, _ in log] == ["gemini"]
    assert backends.layer.cooldown_until("gemini") is None
    chat = chats.load(cid)
    assert chat["events"][0]["type"] == "error" and chat["backend"] == "gemini"
    assert [m["role"] for m in chat["messages"]] == ["user"]


def test_value_error_stops(cfg, world):
    fakes, _ = world
    fakes["gemini"].script = ValueError("mensagem inválida")
    assert types(go(new(fakes), fakes, cfg)) == ["error"]


def test_paid_chosen_with_paid_off_is_skipped_with_event(cfg, world):
    fakes, log = world
    cid = new(fakes, "anthropic", paid=False)
    events = go(cid, fakes, cfg)
    assert events[0] == {"type": "fallback", "from": "anthropic", "to": "gemini",
                         "reason": "pago desligado", "model": fakes["gemini"].model, "tier": None}
    assert [b for b, _ in log] == ["gemini"]
    chat = chats.load(cid)
    assert chat["events"][0]["reason"] == "pago desligado" and chat["backend"] == "gemini"


def test_paid_on_uses_anthropic(cfg, world):
    fakes, _ = world
    events = go(new(fakes, "anthropic", paid=True), fakes, cfg)
    assert events[-1]["backend"] == "anthropic" and events[-1]["switched"] is False


def test_exhausted_with_cooldown_hhmm(cfg, world):
    fakes, _ = world
    for bid in ("gemini", "nvidia", "groq", "openrouter"):
        fakes[bid].script = Unavailable("quota")
    cid = new(fakes)
    events = go(cid, fakes, cfg)
    smallest = min(backends.layer.cooldown_until(b) for b in ("gemini", "nvidia", "groq", "openrouter"))
    last = events[-1]
    assert last["type"] == "error"
    assert last["message"] == "todas as rotas indisponíveis; volta em " + time.strftime(
        "%H:%M", time.localtime(smallest))
    assert last["retry_at"] == smallest
    assert chats.load(cid)["events"][-1]["type"] == "error"


def test_exhausted_uses_smallest_cooldown(cfg, world):
    fakes, _ = world
    backends.layer.set_cooldown("gemini", 3600)
    backends.layer.set_cooldown("nvidia", 120)
    for bid in ("groq", "openrouter"):
        fakes[bid].script = Unavailable("quota")
    events = go(new(fakes), fakes, cfg)
    nvidia = backends.layer.cooldown_until("nvidia")
    assert events[-1]["retry_at"] == nvidia
    assert events[-1]["message"].endswith(time.strftime("%H:%M", time.localtime(nvidia)))


def test_exhausted_without_cooldown_lists_reasons(cfg, world, home):
    fakes, _ = world
    for name in ("gemini", "nvidia", "groq", "openrouter"):
        (home / ".secrets" / f"{name}.key").unlink()
    events = go(new(fakes), fakes, cfg)
    msg = events[-1]["message"]
    assert msg.startswith("todas as rotas indisponíveis: ") and "retry_at" not in events[-1]
    assert "gemini (sem chave)" in msg and "anthropic (pago desligado)" in msg
    assert "volta em" not in msg


def test_reset_after_partial_delta(cfg, world):
    fakes, _ = world
    fakes["gemini"].partial = "meio"
    fakes["gemini"].script = Unavailable("quota")
    cid = new(fakes)
    events = go(cid, fakes, cfg)
    assert types(events) == ["delta", "reset", "fallback", "delta", "done"]
    assert [m["content"] for m in chats.load(cid)["messages"]] == ["oi", "ok de nvidia"]


def test_blank_answer_is_error(cfg, world):
    fakes, _ = world
    fakes["gemini"].script = "   "
    events = go(new(fakes), fakes, cfg)
    assert types(events) == ["delta", "reset", "error"]


def test_chat_deleted_midway(cfg, world):
    fakes, _ = world
    cid = new(fakes)
    gen = (e for e in chain.run(cid, "oi", config=cfg, backends=fakes) if e["type"] != "status")
    assert next(gen)["type"] == "delta"
    chats.delete(cid)
    rest = list(gen)
    assert rest[-1]["type"] == "error" and "não existe" in rest[-1]["message"]


def test_missing_chat_and_empty_text(cfg, world):
    fakes, _ = world
    out = list(chain.run("naoexiste", "oi", config=cfg, backends=fakes))
    assert types(out) == ["error"]
    assert types(go(new(fakes), fakes, cfg, "  ")) == ["error"]


def test_log_has_no_conversation_text(cfg, world):
    from cockpit import logsetup
    logsetup.setup_logging()
    fakes, _ = world
    fakes["gemini"].script = Unavailable("quota")
    go(new(fakes), fakes, cfg, "SEGREDO-DA-CONVERSA")
    logsetup.shutdown_logging()
    log_text = logsetup.log_path().read_bytes().decode("utf-8")
    assert "troca gemini -> nvidia (quota)" in log_text
    assert "SEGREDO-DA-CONVERSA" not in log_text and "ok de nvidia" not in log_text


# ---- respeito mútuo produção <-> app

def test_production_cooldown_is_respected_by_app(cfg, world):
    fakes, log = world
    with backends.runtime._db() as con:  # o mesmo INSERT que o complete() faz
        con.execute("INSERT OR REPLACE INTO cooldown VALUES(?,?)", ("gemini", time.time() + 300))
        con.commit()
    events = go(new(fakes), fakes, cfg)
    assert [b for b, _ in log] == ["nvidia"]
    assert events[0]["from"] == "gemini" and events[0]["reason"].startswith("em pausa até ")


def test_app_cooldown_is_respected_by_production(cfg, world, tmp_path, monkeypatch):
    fakes, _ = world
    runtime = backends.runtime
    fakes["gemini"].script = Unavailable("quota")
    go(new(fakes), fakes, cfg)  # o app pausa o gemini
    assert backends.layer.cooldown_until("gemini")

    from ai_fallback import extras
    called = []
    monkeypatch.setattr(runtime, "routes", lambda: ("claude", "gemini", "groq"))
    monkeypatch.setattr(extras, "config", lambda: {"gemini": {"model": "g"}, "groq": {"model": "q"}})
    monkeypatch.setattr(extras, "call", lambda provider, *a, **k: called.append(provider) or "resp")

    def quota():
        raise runtime.Unavailable("quota")

    assert runtime.complete("x", cwd=tmp_path, primary=quota) == "resp"
    assert called == ["groq"]  # a produção pulou o gemini que o app pausou


# ------------------------------------------------------------------ teto de tempo da MENSAGEM (Épico 10, decisão 5.8)

def test_message_deadline_spent_by_the_first_backend_stops_the_chain_before_the_next(cfg, world):
    fakes, log = world
    cfg["agent"] = {"max_message_seconds": 1}

    class Slow(Fake):
        def send(self, chat, text, system=None):
            self.log.append((self.id, "começou"))
            time.sleep(1.3)  # gasta todo o tempo da mensagem e cai
            raise Unavailable("rate_limited")
    fakes["gemini"] = Slow("gemini", cfg["backends"]["gemini"], log)
    cid = new(fakes)
    events = go(cid, fakes, cfg)
    assert [b for b, _ in log] == ["gemini"]  # o próximo backend nem começou
    done = events[-1]
    assert done["type"] == "done" and done["text"].startswith("Parei: passou de 1 s nesta mensagem")
    assert chats.load(cid)["messages"][-1]["content"] == done["text"]


def test_message_deadline_not_spent_lets_the_chain_fall_through_normally(cfg, world):
    fakes, log = world
    cfg["agent"] = {"max_message_seconds": 60}
    fakes["gemini"].script = Unavailable("rate_limited")
    events = go(new(fakes), fakes, cfg)
    assert events[-1]["type"] == "done" and events[-1]["text"] == "ok de nvidia"
