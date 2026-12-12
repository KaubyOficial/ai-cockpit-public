"""Story 4.3 — memória para backends HTTP, com ai-memory FALSO (`fake_memory_api.py`)."""
import http.client
import json
import threading
import time

import pytest

import fake_memory_api
from cockpit import backends, chain, chats, keys, logsetup, memory, server
from cockpit import config as cfgmod


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """ai-memory falso de pé, com o token gravado onde `memory.token_path()` procura."""
    token_dir = tmp_path / "aim" / "auth-tokens"
    token_dir.mkdir(parents=True)
    (token_dir / "default").write_bytes(fake_memory_api.TOKEN.encode("utf-8"))
    monkeypatch.setenv("AI_MEMORY_DATA_DIR", str(tmp_path / "aim"))
    srv = fake_memory_api.FakeMemory().start()
    yield srv
    srv.stop()


@pytest.fixture
def config(fake):
    cfg = cfgmod.load_config()
    cfg["memory"] = {**cfg["memory"], "base_url": fake.url, "record_every_n": 2,
                     "max_context_chars": 4000}
    return cfg


@pytest.fixture
def cfg_mem(config):
    return memory.settings(config)


class Recorder(backends.Backend):
    """Backend HTTP real (available/enabled) que guarda o `system` que recebeu."""

    def __init__(self, backend_id, cfg_, answers=None):
        super().__init__(backend_id, cfg_)
        self.systems = []
        self.answers = list(answers or [])

    def send(self, chat, text, system=None):
        self.systems.append(system)
        answer = self.answers.pop(0) if self.answers else f"ok de {self.id}"
        yield {"type": "delta", "text": answer}
        yield {"type": "done", "text": answer, "model": "m", "usage": {}, "backend": self.id}


@pytest.fixture
def world(config, home):
    secrets = home / ".secrets"
    secrets.mkdir()
    for bid, c in config["backends"].items():
        if "key_file" in c:
            (secrets / c["key_file"].split("/")[-1]).write_bytes(f"secret-{bid}-0123456789".encode())
    return {bid: Recorder(bid, c) for bid, c in config["backends"].items()}


def folder(tmp_path, name="meu-projeto"):
    path = tmp_path / name
    path.mkdir(exist_ok=True)
    return str(path)


def drain(config, world, chat_id, text):
    events = list(chain.run(chat_id, text, config=config, backends=world))
    for thread in threading.enumerate():
        if thread.name.startswith("memory-record-"):
            thread.join(10)
    return events


# ------------------------------------------------------------------ projeto

def test_project_is_workspace_default_and_folder_name_as_on_disk(cfg_mem):
    assert memory.project_for(r"C:\Users\x\Projetos\ai-cockpit", cfg_mem) == ("default", "ai-cockpit")
    assert memory.project_for("C:/Users/x/Meu Projeto/", cfg_mem) == ("default", "Meu Projeto")
    assert memory.project_for(r"D:\Acme Corp", cfg_mem) == ("default", "Acme Corp")


def test_no_folder_means_no_project(cfg_mem):
    assert memory.project_for(None, cfg_mem) is None
    assert memory.project_for("   ", cfg_mem) is None


def test_marker_file_overrides_workspace_and_project(tmp_path, cfg_mem):
    root = tmp_path / "repo"
    sub = root / "apps" / "web"
    sub.mkdir(parents=True)
    (root / ".ai-memory.toml").write_bytes(b'workspace = "clientes"\nproject = "loja"\n')
    assert memory.project_for(str(sub), cfg_mem) == ("clientes", "loja")


def test_settings_absent_or_disabled_is_none(config):
    assert memory.settings({}) is None
    assert memory.settings({"memory": {"enabled": False}}) is None
    assert memory.settings(config)["record_every_n"] == 2


def test_memory_config_validation(tmp_path):
    base = cfgmod.load_config()
    for bad in ({"max_context_chars": 10}, {"record_every_n": 0}, {"enabled": "sim"},
                {"base_url": ""}):
        folder_ = tmp_path / ("cfg" + str(abs(hash(str(bad)))))
        folder_.mkdir()
        data = dict(base)
        data["memory"] = bad
        (folder_ / "backends.json").write_bytes(json.dumps(data).encode("utf-8"))
        with pytest.raises(cfgmod.ConfigError):
            cfgmod.load_config(folder_)


def test_unknown_memory_key_is_tolerated(tmp_path):
    base = cfgmod.load_config()
    base["memory"] = {**base["memory"], "chave_futura": 1}
    folder_ = tmp_path / "cfg"
    folder_.mkdir()
    (folder_ / "backends.json").write_bytes(json.dumps(base).encode("utf-8"))
    assert cfgmod.load_config(folder_)["memory"]["chave_futura"] == 1


def test_local_json_merges_memory_block(tmp_path):
    base = cfgmod.load_config()
    folder_ = tmp_path / "cfg"
    folder_.mkdir()
    (folder_ / "backends.json").write_bytes(json.dumps(base).encode("utf-8"))
    (folder_ / "local.json").write_bytes(json.dumps({"memory": {"max_context_chars": 2500}}).encode())
    merged = cfgmod.load_config(folder_)["memory"]
    assert merged["max_context_chars"] == 2500 and merged["base_url"] == base["memory"]["base_url"]


# ------------------------------------------------------------------ ler contexto

def seed(fake, project="meu-projeto"):
    scope = ("default", project)
    fake.pages[scope] = {
        "cockpit/chat-a.md": {"title": "Chat do cockpit: decisão",
                              "body": "**Usuário:** qual o código?\n\n**Assistente (gemini):** Combinado: o código é ZEBRA-4412."},
    }
    fake.handoffs[scope] = [{"state": "open", "summary": "Sessão anterior parou no deploy.",
                             "open_questions": ["Falta validar o token"], "next_steps": ["Rodar testes"]}]
    return scope


def test_context_has_handoff_and_page_bodies_and_never_consumes(tmp_path, fake, cfg_mem):
    seed(fake)
    ctx = memory.context_for(folder(tmp_path), "qual era o código mesmo?", cfg_mem)
    assert ctx.project == "meu-projeto"
    assert "Sessão anterior parou no deploy." in ctx.text and "Falta validar o token" in ctx.text
    assert "ZEBRA-4412" in ctx.text
    assert ctx.text.startswith("Memória compartilhada (ai-memory), projeto «meu-projeto»")
    assert not fake.consumed
    assert not any(p.startswith(("/handoff", "/brief")) for p in fake.paths())
    assert all(r["method"] == "GET" for r in fake.requests if r["path"] != "/healthz")


def test_token_goes_only_in_header_not_in_text(tmp_path, fake, cfg_mem):
    seed(fake)
    ctx = memory.context_for(folder(tmp_path), "código", cfg_mem)
    assert fake_memory_api.TOKEN not in ctx.text
    assert all(fake_memory_api.TOKEN not in json.dumps(r) for r in fake.requests)


def test_missing_project_is_empty_context_not_error(tmp_path, fake, cfg_mem):
    ctx = memory.context_for(folder(tmp_path, "projeto-novo"), "oi", cfg_mem)
    assert ctx.text == ""


def test_context_respects_cap_and_marks_truncation(tmp_path, fake, config):
    scope = seed(fake)
    fake.pages[scope]["cockpit/grande.md"] = {"title": "Grande", "body": "palavra " * 3000}
    config["memory"]["max_context_chars"] = 800
    ctx = memory.context_for(folder(tmp_path), "código", memory.settings(config))
    assert len(ctx.text) <= 800
    assert "[… contexto cortado: limite de 800 caracteres]" in ctx.text or "ZEBRA-4412" in ctx.text


def test_truncate_exact_and_clean():
    text = "linha um\nlinha dois\nlinha tres " * 50
    out = memory._truncate(text, 200)
    assert len(out) <= 200 and out.endswith("caracteres]")
    assert memory._truncate("curto", 200) == "curto"


def test_search_query_is_safe_fts():
    assert memory._search_query('foo-bar "baz" (x) a') == '"foo" OR "bar" OR "baz"'
    assert memory._search_query("") == ""


def test_wrong_token_is_off(tmp_path, fake, cfg_mem, monkeypatch):
    seed(fake)
    token = tmp_path / "aim" / "auth-tokens" / "default"
    token.write_bytes(b"outro-token")
    with pytest.raises(memory.MemoryOff, match="recusou o token"):
        memory.context_for(folder(tmp_path), "oi", cfg_mem)


def test_missing_token_is_off(tmp_path, fake, cfg_mem):
    (tmp_path / "aim" / "auth-tokens" / "default").unlink()
    with pytest.raises(memory.MemoryOff, match="token"):
        memory.context_for(folder(tmp_path), "oi", cfg_mem)


def test_server_down_is_off_fast(tmp_path, fake, cfg_mem):
    seed(fake)
    fake.stop()
    started = time.monotonic()
    with pytest.raises(memory.MemoryOff, match="não responde"):
        memory.context_for(folder(tmp_path), "oi", cfg_mem)
    assert time.monotonic() - started < memory.TIMEOUT + 0.5


def test_slow_server_times_out_within_budget(tmp_path, fake, cfg_mem, monkeypatch):
    seed(fake)
    monkeypatch.setattr(memory, "TIMEOUT", 0.4)
    fake.delay = 1.5
    started = time.monotonic()
    with pytest.raises(memory.MemoryOff):
        memory.context_for(folder(tmp_path), "oi", cfg_mem)
    assert time.monotonic() - started < 1.2


# ------------------------------------------------------------------ cadeia (injeção)

def test_http_backend_gets_context_in_system_and_chat_memory_is_set(tmp_path, fake, config, world):
    seed(fake)
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    events = drain(config, world, chat["id"], "qual era o código?")
    system = world["gemini"].systems[0]
    assert "ZEBRA-4412" in system and system.startswith("Memória compartilhada")
    mem = [e for e in events if e["type"] == "memory"]
    assert len(mem) == 1 and mem[0]["state"] == "on" and mem[0]["project"] == "meu-projeto"
    saved = chats.load(chat["id"])["memory"]
    assert saved["state"] == "on" and saved["project"] == "meu-projeto" and saved["injected_at"]
    # 2ª mensagem: o sistema continua levando o contexto, sem nova busca
    before = len(fake.requests)
    drain(config, world, chat["id"], "e agora?")
    assert "ZEBRA-4412" in world["gemini"].systems[1]
    assert not [r for r in fake.requests[before:] if r["method"] == "GET"]


def test_system_given_by_caller_is_kept(tmp_path, fake, config, world):
    seed(fake)
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    list(chain.run(chat["id"], "código?", config=config, backends=world, system="Seja breve."))
    assert world["gemini"].systems[0].startswith("Seja breve.\n\nMemória compartilhada")


def test_chat_without_folder_has_no_memory_and_no_network(fake, config, world):
    chat = chats.new_chat("gemini", "m")
    events = drain(config, world, chat["id"], "oi")
    assert world["gemini"].systems == [None]
    assert not [e for e in events if e["type"] == "memory"]
    assert fake.requests == []
    assert chats.load(chat["id"])["memory"]["state"] == "no_folder"


def test_memory_off_in_config_never_touches_network(tmp_path, fake, config, world):
    seed(fake)
    config["memory"]["enabled"] = False
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    drain(config, world, chat["id"], "oi")
    assert fake.requests == [] and world["gemini"].systems == [None]
    assert chats.load(chat["id"])["memory"] is None


def test_server_down_chat_proceeds_with_memory_off_event(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    base_url = config["memory"]["base_url"]
    fake.stop()
    events = drain(config, world, chat["id"], "oi")
    assert events[-1]["type"] == "done" and events[-1]["text"] == "ok de gemini"
    off = [e for e in events if e["type"] == "memory"]
    assert off and off[0]["state"] == "off" and off[0]["label"] == "memória desligada"
    assert world["gemini"].systems == [None]
    saved = chats.load(chat["id"])["memory"]
    assert saved["state"] == "off" and saved["reason"]
    assert fake_memory_api.TOKEN not in json.dumps(saved) and base_url


def test_cli_backend_gets_memory_in_system_too(tmp_path, fake, config, world):
    """Os hooks dos CLIs só injetam o handoff da sessão anterior (medido 10/11): o contexto
    durável (páginas resumidas) chega ao Claude Code/Codex pelo `system` da cadeia."""
    seed(fake)

    class CliFake(Recorder):
        kind = "cli"

        def usable_for(self, chat):
            return True, ""

        def available(self):
            return True, ""

    world["claude_code"] = CliFake("claude_code", config["backends"]["claude_code"])
    chat = chats.new_chat("claude_code", "sonnet", project_dir=folder(tmp_path))
    events = drain(config, world, chat["id"], "qual era o código?")
    assert "ZEBRA-4412" in world["claude_code"].systems[0]
    assert [e["state"] for e in events if e["type"] == "memory"] == ["on"]
    assert chats.load(chat["id"])["memory"]["state"] == "on"


def test_cli_backend_without_folder_touches_no_network(fake, config, world):
    class CliFake(Recorder):
        kind = "cli"

        def usable_for(self, chat):
            return True, ""

        def available(self):
            return True, ""

    world["claude_code"] = CliFake("claude_code", config["backends"]["claude_code"])
    chat = chats.new_chat("claude_code", "sonnet")
    drain(config, world, chat["id"], "oi")
    assert fake.requests == [] and world["claude_code"].systems == [None]


# ------------------------------------------------------------------ gravar

def test_record_every_n_messages_incremental_without_duplicates(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    cid = chat["id"]
    world["gemini"].answers = ["Combinado: o código é ZEBRA-4412.", "Anotado.", "ok 3", "ok 4"]
    drain(config, world, cid, "vamos combinar um código")       # 2 mensagens -> grava (N=2)
    events_1 = [(i["url"].split("event=")[1].split("&")[0]) for i in fake.batches]
    assert events_1 == ["session-start", "user-prompt-submit", "stop"]
    first = fake.batches[1]
    assert first["body"]["prompt"] == "vamos combinar um código"
    assert "agent=cockpit-api" in first["url"] and "extension=ai-cockpit" in first["url"]
    assert "workspace=default" in first["url"] and "project=meu-projeto" in first["url"]
    sid = f"cockpit-{cid}"
    assert all(f"session_id={sid}" in i["url"] for i in fake.batches)
    drain(config, world, cid, "e o segundo assunto")            # +2 -> só o que é novo
    events_2 = [(i["url"].split("event=")[1].split("&")[0]) for i in fake.batches[3:]]
    assert events_2 == ["user-prompt-submit", "stop"]           # sem novo session-start
    assert fake.batches[3]["body"]["prompt"] == "e o segundo assunto"
    mem = chats.load(cid)["memory"]
    assert mem["recorded_n"] == 4 and mem["recorded_at"] and mem["open"] is True and mem["state"] == "on"


def test_assistant_reply_is_recorded_as_page_overwritten_each_time(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    cid = chat["id"]
    world["gemini"].answers = ["Combinado: o código é ZEBRA-4412.", "Anotado."]
    drain(config, world, cid, "vamos combinar um código")
    pages = fake.pages[("default", "meu-projeto")]
    assert list(pages) == [f"cockpit/{cid}.md"]
    body = pages[f"cockpit/{cid}.md"]["body"]
    assert "**Usuário:** vamos combinar um código" in body
    assert "**Assistente (gemini):** Combinado: o código é ZEBRA-4412." in body
    drain(config, world, cid, "segunda")
    pages = fake.pages[("default", "meu-projeto")]
    assert list(pages) == [f"cockpit/{cid}.md"]                  # a mesma página, não outra
    assert "Anotado." in pages[f"cockpit/{cid}.md"]["body"] and "ZEBRA-4412" in pages[f"cockpit/{cid}.md"]["body"]


def test_below_n_does_not_record(tmp_path, fake, config, world):
    config["memory"]["record_every_n"] = 6
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    drain(config, world, chat["id"], "oi")
    assert fake.batches == [] and not any(r["method"] == "POST" for r in fake.requests)


def test_close_chat_flushes_and_ends_session_then_new_session_starts(tmp_path, fake, config, world):
    config["memory"]["record_every_n"] = 10
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    cid = chat["id"]
    drain(config, world, cid, "oi")
    assert fake.batches == []
    assert memory.close_chat(cid, config) is True
    names = [i["url"].split("event=")[1].split("&")[0] for i in fake.batches]
    assert names == ["session-start", "user-prompt-submit", "stop", "session-end"]
    mem = chats.load(cid)["memory"]
    assert mem["open"] is False and mem["session"] == 2
    assert memory.close_chat(cid, config) is False                # nada novo: não repete
    config["memory"]["record_every_n"] = 2
    drain(config, world, cid, "volta")                           # nova sessão, id novo
    assert all(f"session_id=cockpit-{cid}-2" in i["url"] for i in fake.batches[4:])
    assert fake.batches[4]["url"].startswith("/hook?event=session-start")


def test_cli_exchanges_are_not_recorded_here(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    cid = chat["id"]
    chats.append_message(cid, "user", "feito pelo claude", backend="claude_code", model="s")
    chats.append_message(cid, "assistant", "resposta do CLI", backend="claude_code", model="s")
    chats.append_message(cid, "user", "agora pela api", backend="gemini", model="m")
    chats.append_message(cid, "assistant", "resposta da api", backend="gemini", model="m")
    assert memory.record(cid, config, {"claude_code"}) is True
    prompts = [i["body"].get("prompt") for i in fake.batches if "prompt" in i["body"]]
    assert prompts == ["agora pela api"]
    body = fake.pages[("default", "meu-projeto")][f"cockpit/{cid}.md"]["body"]
    assert "resposta do CLI" not in body and "resposta da api" in body


def test_recording_failure_marks_off_and_retries_without_losing(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    cid = chat["id"]
    fake.fail_batch = True
    drain(config, world, cid, "primeira")
    mem = chats.load(cid)["memory"]
    assert mem["state"] == "off" and mem.get("recorded_n", 0) == 0
    fake.fail_batch = False
    drain(config, world, cid, "segunda")
    prompts = [i["body"]["prompt"] for i in fake.batches if "prompt" in i["body"]]
    assert prompts == ["primeira", "segunda"]                    # nada perdido, nada repetido
    assert chats.load(cid)["memory"]["state"] == "on"


def test_secrets_are_masked_before_going_to_memory(tmp_path, fake, config, world):
    chat = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))
    keys.read_key("gemini", config["backends"]["gemini"]["key_file"])  # registra a chave como conhecida
    drain(config, world, chat["id"], "minha chave secret-gemini-0123456789 ok")
    sent = json.dumps(fake.batches) + json.dumps([v for d in fake.pages.values() for v in d.values()])
    assert "secret-gemini-0123456789" not in sent and "***" in sent


# ------------------------------------------------------------------ servidor do app

PORT = 5399


@pytest.fixture
def app(config, world):
    logsetup.setup_logging()
    httpd = server.make_server(PORT, config=config, backends=world, web_dir=None)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def api(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if method in ("POST", "PATCH", "PUT", "DELETE") else {}
    conn.request(method, path, body=data if data is not None else (b"{}" if headers else None),
                 headers=headers)
    resp = conn.getresponse()
    payload = json.loads(resp.read().decode("utf-8") or "{}")
    conn.close()
    return resp.status, payload


def test_api_memory_status_on_and_off(app, fake):
    status, payload = api("GET", "/api/memory")
    assert status == 200 and payload["state"] == "on"
    fake.stop()
    status, payload = api("GET", "/api/memory")
    assert payload["state"] == "off" and payload["label"] == "memória desligada"


def test_api_close_memory_and_delete_flush(app, fake, tmp_path, world):
    cid = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))["id"]
    chats.append_message(cid, "user", "x", backend="gemini", model="m")
    chats.append_message(cid, "assistant", "y", backend="gemini", model="m")
    status, payload = api("POST", f"/api/chats/{cid}/memory/close")
    assert status == 200 and payload["recorded"] is True and payload["memory"]["open"] is False
    cid2 = chats.new_chat("gemini", "m", project_dir=folder(tmp_path, "outro"))["id"]
    chats.append_message(cid2, "user", "z", backend="gemini", model="m")
    status, _ = api("DELETE", f"/api/chats/{cid2}")
    assert status == 200
    assert any("session-end" in i["url"] and f"cockpit-{cid2}" in i["url"] for i in fake.batches)


def test_api_close_memory_with_server_down_does_not_fail(app, fake, tmp_path):
    cid = chats.new_chat("gemini", "m", project_dir=folder(tmp_path))["id"]
    chats.append_message(cid, "user", "x", backend="gemini", model="m")
    fake.stop()
    status, payload = api("POST", f"/api/chats/{cid}/memory/close")
    assert status == 200 and payload["recorded"] is False and payload["memory"]["state"] == "off"
