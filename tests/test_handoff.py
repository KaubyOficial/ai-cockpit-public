"""Story 2.4 — passagem de contexto entre backends.

Unidade do montador de resumo (teto, ordem, marca), do que cada sessão de CLI já viu, da
cadeia (troca manual e automática, CLI -> HTTP, HTTP -> CLI, CLI -> outro CLI, volta ao
CLI antigo), da config e do CLI com o `claude` falso. A conversa real fica em
`test_handoff_real.py`.
"""
import json
import sys
from pathlib import Path

import pytest

from cockpit import backends, chain, chats, cli_backends, handoff, procs
from cockpit import config as cfgmod
from cockpit.backends import Unavailable

FAKE = str(Path(__file__).resolve().parent / "fake_claude.py")


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture(autouse=True)
def no_leftovers():
    yield
    procs.kill_all()
    assert procs.running() == []


def msg(role, content, backend=None):
    return {"role": role, "content": content, "backend": backend}


# ---------------------------------------------------------------- montador

def test_summary_empty_history_is_nothing():
    assert handoff.build_summary([], ["claude_code"], 5000) == ""
    assert handoff.build_summary([msg("user", "   ")], ["x"], 5000) == ""


def test_summary_has_mark_order_and_roles():
    history = [msg("user", "primeira", "claude_code"), msg("assistant", "resposta 1", "claude_code"),
               msg("user", "segunda", "gemini"), msg("assistant", "resposta 2", "gemini")]
    text = handoff.build_summary(history, ["claude_code", "gemini"], 5000)
    assert "contexto vindo de claude_code, gemini" in text
    order = [text.index(s) for s in ("primeira", "resposta 1", "segunda", "resposta 2")]
    assert order == sorted(order)
    assert "Assistente (gemini): resposta 2" in text and "Usuário: primeira" in text
    assert text.rstrip().endswith("[fim do contexto]")


@pytest.mark.parametrize("cap", [1000, 1500, 3000, 30000])
def test_summary_respects_cap_and_keeps_the_newest(cap):
    history = [msg("user" if i % 2 == 0 else "assistant", f"mensagem-{i:03d} " + "x" * 200, "gemini")
               for i in range(200)]
    text = handoff.build_summary(history, ["gemini"], cap)
    assert len(text) <= cap
    assert "mensagem-199" in text          # a mais nova nunca sai
    assert "mensagem-000" not in text      # a mais antiga saiu
    assert "omitida" in text
    kept = [int(t.split("-")[1][:3]) for t in text.split() if t.startswith("mensagem-")]
    assert kept == sorted(kept) and kept[-1] == 199 and kept == list(range(kept[0], 200))


def test_summary_fits_whole_history_without_omission_note():
    history = [msg("user", "a"), msg("assistant", "b", "gemini")]
    text = handoff.build_summary(history, ["gemini"], 1000)
    assert "omitida" not in text


def test_summary_single_huge_newest_message_keeps_its_end():
    history = [msg("user", "ZZ-VELHA"), msg("assistant", "A" * 5000 + "FIM-IMPORTANTE", "gemini")]
    text = handoff.build_summary(history, ["gemini"], 1200)
    assert len(text) <= 1200
    assert "FIM-IMPORTANTE" in text and "[…]" in text
    assert "ZZ-VELHA" not in text and "1 mensagem(ns) mais antiga(s) omitida(s)" in text


def test_summary_is_deterministic_and_rejects_tiny_cap():
    history = [msg("user", "oi"), msg("assistant", "olá", "gemini")]
    assert handoff.build_summary(history, ["gemini"], 2000) == handoff.build_summary(history, ["gemini"], 2000)
    with pytest.raises(ValueError):
        handoff.build_summary(history, ["gemini"], 10)


def test_max_chars_from_config():
    assert handoff.max_chars({}) == 30000
    assert handoff.max_chars({"handoff_max_chars": 5000}) == 5000
    assert handoff.max_chars({"handoff_max_chars": 3}) == 30000
    assert cfgmod.load_config()["handoff_max_chars"] == 30000


# ---------------------------------------------------------------- o que cada sessão viu

def test_unseen_by_cli_session():
    chat = {"cli_session": {"claude": "s1"}, "messages": [
        msg("user", "q1", "claude_code"), msg("assistant", "a1", "claude_code"),
        msg("user", "q2", "gemini"), msg("assistant", "a2", "gemini"), msg("user", "q3", "gemini")]}
    seen = handoff.unseen_by(chat, "claude_code", "claude")
    assert [m["content"] for m in seen] == ["q2", "a2", "q3"]
    chat["cli_session"] = {}
    assert len(handoff.unseen_by(chat, "claude_code", "claude")) == 5  # sem sessão: tudo


def test_last_answerer():
    assert handoff.last_answerer([]) is None
    assert handoff.last_answerer([msg("user", "q", "x"), msg("assistant", "a", "y"), msg("user", "q")]) == "y"


# ---------------------------------------------------------------- cadeia

class Fake(backends.Backend):
    """Backend com `send` roteirizado; `kind="cli"` simula quem só vê a própria sessão."""

    def __init__(self, backend_id, kind="http", session_key=None, script=None):
        super().__init__(backend_id, {"enabled": True, "paid": False, "model": f"m-{backend_id}"})
        self.kind = kind
        self.session_key = session_key
        self.script = script
        self.calls = []

    def available(self):
        return True, ""

    def send(self, chat, text, system=None):
        self.calls.append({"history": backends.history_of(chat, text), "text": text})
        if isinstance(self.script, BaseException):
            raise self.script
        answer = f"resposta de {self.id}"
        yield {"type": "delta", "text": answer}
        done = {"type": "done", "text": answer, "model": self.model, "usage": None, "backend": self.id}
        if self.kind == "cli":
            done["cli_session"] = {self.session_key: f"sessao-{self.id}"}
        yield done


@pytest.fixture
def table():
    return {"gemini": Fake("gemini"), "groq": Fake("groq"),
            "claude_code": Fake("claude_code", "cli", "claude"),
            "codex": Fake("codex", "cli", "codex")}


@pytest.fixture
def cfg():
    config = cfgmod.load_config()
    config["order"] = ["gemini", "groq"]
    return config


def talk(cid, text, cfg, table):
    return [e for e in chain.run(cid, text, config=cfg, backends=table) if e["type"] != "status"]  # status: test_status_events.py


def kinds(events):
    return [e["type"] for e in events]


def switch(cid, backend_id, table):
    """Troca manual: o que o PATCH / `--backend` fazem."""
    chats.set_fields(cid, backend=backend_id, model=table[backend_id].model)


def test_cli_to_http_manual_switch_history_carries_the_fact(cfg, table):
    cid = chats.new_chat("claude_code", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "o número secreto é 7341", cfg, table)
    switch(cid, "gemini", table)
    events = talk(cid, "qual é o número secreto?", cfg, table)
    assert kinds(events) == ["handoff", "delta", "done"]
    assert events[0] == {"type": "handoff", "from": "claude_code", "to": "gemini",
                         "chars": len("o número secreto é 7341") + len("resposta de claude_code"),
                         "via": "history"}
    sent = table["gemini"].calls[0]
    assert sent["text"] == "qual é o número secreto?"            # nada duplicado no texto
    assert sent["history"][0] == {"role": "user", "content": "o número secreto é 7341"}
    assert chats.load(cid)["events"][-1]["type"] == "handoff"


def test_http_to_cli_gets_summary_in_front_of_the_message(cfg, table):
    cid = chats.new_chat("gemini", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "o código é AZUL-9", cfg, table)
    switch(cid, "claude_code", table)
    events = talk(cid, "qual era o código?", cfg, table)
    assert kinds(events) == ["handoff", "delta", "done"]
    sent = table["claude_code"].calls[0]["text"]
    assert "contexto vindo de gemini" in sent and "AZUL-9" in sent
    assert sent.rstrip().endswith("qual era o código?")
    assert events[0]["via"] == "prompt" and events[0]["chars"] == len(sent) - len("\n\nqual era o código?")
    assert chats.load(cid)["messages"][-2]["content"] == "qual era o código?"  # o chat guarda o texto limpo


def test_cli_to_other_cli(cfg, table):
    cid = chats.new_chat("claude_code", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "fato um", cfg, table)
    switch(cid, "codex", table)
    talk(cid, "e agora?", cfg, table)
    sent = table["codex"].calls[0]["text"]
    assert "contexto vindo de claude_code" in sent and "fato um" in sent


def test_return_to_old_cli_resumes_session_and_gets_only_what_it_missed(cfg, table):
    cid = chats.new_chat("claude_code", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "fato do claude", cfg, table)
    switch(cid, "gemini", table)
    talk(cid, "fato novo do gemini", cfg, table)
    switch(cid, "claude_code", table)
    talk(cid, "o que mudou?", cfg, table)
    chat = chats.load(cid)
    assert chat["cli_session"]["claude"] == "sessao-claude_code"      # sessão guardada, não perdida
    sent = table["claude_code"].calls[1]["text"]
    assert "fato novo do gemini" in sent and "resposta de gemini" in sent
    assert "fato do claude" not in sent                                # o que ele já viu não repete
    # e agora a sessão está em dia: nada a resumir
    talk(cid, "mais uma", cfg, table)
    assert table["claude_code"].calls[2]["text"] == "mais uma"


def test_same_backend_again_has_no_handoff(cfg, table):
    cid = chats.new_chat("gemini", "m")["id"]
    talk(cid, "um", cfg, table)
    assert kinds(talk(cid, "dois", cfg, table)) == ["delta", "done"]
    assert [e["type"] for e in chats.load(cid)["events"]] == []


def test_first_message_has_no_handoff(cfg, table):
    cid = chats.new_chat("claude_code", "m", project_dir=str(Path.cwd()))["id"]
    assert kinds(talk(cid, "oi", cfg, table)) == ["delta", "done"]
    assert table["claude_code"].calls[0]["text"] == "oi"


def test_http_to_http_fallback_stays_as_before(cfg, table):
    table["gemini"].script = Unavailable("chat_rate_limit")
    cid = chats.new_chat("groq", "m")["id"]
    talk(cid, "um", cfg, table)
    switch(cid, "gemini", table)
    assert kinds(talk(cid, "dois", cfg, table)) == ["fallback", "delta", "done"]


def test_automatic_fallback_cli_to_http_emits_handoff_after_fallback(cfg, table):
    cid = chats.new_chat("claude_code", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "o número secreto é 7341", cfg, table)
    table["claude_code"].script = Unavailable("limite")
    events = talk(cid, "qual é o número secreto?", cfg, table)
    assert kinds(events) == ["fallback", "handoff", "delta", "done"]
    assert events[1]["from"] == "claude_code" and events[1]["to"] == "gemini"
    chat = chats.load(cid)
    assert [e["type"] for e in chat["events"]] == ["fallback", "handoff"]
    assert chat["backend"] == "gemini"
    assert any("7341" in m["content"] for m in table["gemini"].calls[0]["history"])


def test_automatic_fallback_http_to_cli_carries_summary(cfg, table):
    cfg["order"] = ["claude_code"]
    table["gemini"].script = Unavailable("limite")
    cid = chats.new_chat("groq", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "a chave é X-77", cfg, table)           # groq responde
    chats.set_fields(cid, backend="gemini", model="m")
    events = talk(cid, "qual a chave?", cfg, table)    # gemini falha -> claude_code
    assert kinds(events) == ["fallback", "handoff", "delta", "done"]
    assert "X-77" in table["claude_code"].calls[0]["text"]


def test_handoff_cap_comes_from_config(cfg, table):
    cfg["handoff_max_chars"] = 1000
    cid = chats.new_chat("gemini", "m", project_dir=str(Path.cwd()))["id"]
    for i in range(30):
        chats.append_message(cid, "user", f"pergunta-{i:02d} " + "y" * 150, backend="gemini", model="m")
        chats.append_message(cid, "assistant", f"resposta-{i:02d} " + "z" * 150, backend="gemini", model="m")
    switch(cid, "claude_code", table)
    events = talk(cid, "oi", cfg, table)
    assert events[0]["type"] == "handoff" and events[0]["chars"] <= 1000
    assert "resposta-29" in table["claude_code"].calls[0]["text"]


def test_log_has_no_conversation_text(cfg, table, tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    cid = chats.new_chat("gemini", "m", project_dir=str(Path.cwd()))["id"]
    talk(cid, "SEGREDO-NO-LOG", cfg, table)
    switch(cid, "claude_code", table)
    talk(cid, "outra", cfg, table)
    assert "SEGREDO-NO-LOG" not in caplog.text


# ---------------------------------------------------------------- config

def test_config_validates_handoff_max_chars(tmp_path):
    folder = tmp_path / "cfg"
    folder.mkdir()
    base = json.loads((Path(__file__).resolve().parent.parent / "config" / "backends.json").read_bytes())
    for bad in (0, 999, -5, "30000", True, 1.5):
        base["handoff_max_chars"] = bad
        (folder / "backends.json").write_bytes(json.dumps(base).encode())
        with pytest.raises(cfgmod.ConfigError, match="handoff_max_chars"):
            cfgmod.load_config(folder)
    base["handoff_max_chars"] = 1000
    (folder / "backends.json").write_bytes(json.dumps(base).encode())
    assert cfgmod.load_config(folder)["handoff_max_chars"] == 1000
    (folder / "local.json").write_bytes(json.dumps({"handoff_max_chars": 8000}).encode())
    assert cfgmod.load_config(folder)["handoff_max_chars"] == 8000
    (folder / "local.json").write_bytes(json.dumps({"handoff_max_chars": 5}).encode())
    with pytest.raises(cfgmod.ConfigError, match="local.json"):
        cfgmod.load_config(folder)


# ---------------------------------------------------------------- CLI de verdade (falso) + comando

def test_fake_claude_receives_the_summary_on_stdin_and_resumes(tmp_path, monkeypatch, cfg):
    log = tmp_path / "calls.jsonl"
    state = tmp_path / "fake-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    project = tmp_path / "projeto"
    project.mkdir()
    claude = cli_backends.ClaudeCodeBackend("claude_code", dict(cfgmod.load_config()["backends"]["claude_code"]))
    monkeypatch.setattr(claude, "executable", lambda: [sys.executable, FAKE])
    table = {"claude_code": claude, "gemini": Fake("gemini")}
    cid = chats.new_chat("claude_code", "m", project_dir=str(project))["id"]

    def calls():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    talk(cid, "primeira ao claude", cfg, table)
    switch(cid, "gemini", table)
    talk(cid, "FATO-DO-GEMINI", cfg, table)
    switch(cid, "claude_code", table)
    events = talk(cid, "volta", cfg, table)
    assert kinds(events)[0] == "handoff" and events[-1]["type"] == "done"
    first, second = calls()
    assert "--resume" not in first["argv"] and first["stdin"] == "primeira ao claude"
    session = chats.load(cid)["cli_session"]["claude"]
    assert second["argv"][second["argv"].index("--resume") + 1] == session
    assert "contexto vindo de gemini" in second["stdin"] and "FATO-DO-GEMINI" in second["stdin"]
    assert "primeira ao claude" not in second["stdin"]
    assert second["stdin"].rstrip().endswith("volta")


def test_cli_chat_command_prints_handoff(tmp_path, monkeypatch, capsys):
    from cockpit import __main__ as main_mod
    monkeypatch.chdir(tmp_path)
    config = cfgmod.load_config()
    table = {"gemini": Fake("gemini"), "claude_code": Fake("claude_code", "cli", "claude")}
    monkeypatch.setattr(main_mod, "load_config", lambda: config)
    monkeypatch.setattr(main_mod.backends_mod, "load_backends", lambda c: table)
    assert main_mod.main(["chat", "--backend", "gemini", "--dir", str(tmp_path), "um fato"]) == 0
    cid = capsys.readouterr().out.strip().splitlines()[-1].split(": ")[1]
    assert main_mod.main(["chat", "--chat", cid, "--backend", "claude_code", "e agora"]) == 0
    out = capsys.readouterr().out
    assert "[contexto passado de gemini para claude_code:" in out
