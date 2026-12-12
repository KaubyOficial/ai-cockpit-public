"""Story 8.6 (servidor): lista de skills, --add-dir, `mcp` por chat e injeção em backends sem `/`."""
import http.client
import json
import threading

import pytest

from cockpit import backends, chain, chats, cli_backends, logsetup, server, skills
from cockpit import config as cfgmod


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    skills.clear_cache()
    yield
    skills.clear_cache()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def tree(tmp_path):
    """HOME falso + `ws` (sem .git, com .claude) > `repo` (com .git, com .claude próprio) > `repo/sub`."""
    home = tmp_path / "home"
    write(home / ".claude" / "skills" / "humanizer" / "SKILL.md",
          "---\nname: humanizer\ndescription: |\n  Tira cara de IA.\n  Segunda linha.\nallowed-tools:\n  - Read\n---\n# H\nCorpo $ARGUMENTS fim\n")
    write(home / ".claude" / "skills" / "vazia" / "outro.txt", "sem SKILL.md")
    write(home / ".claude" / "commands" / "plano.md", "---\ndescription: \"Faz plano\"\n---\n# Plano\nPasso 1\n")
    write(home / ".claude" / "commands" / "grupo" / "interno.md", "# So titulo\ntexto\n")
    plugin = tmp_path / "plug"
    write(plugin / "skills" / "watch" / "SKILL.md", "---\ndescription: Olha video\n---\nCorpo\n")
    write(home / ".claude" / "plugins" / "installed_plugins.json", json.dumps(
        {"version": 2, "plugins": {"meu-plugin@mkt": [{"installPath": str(plugin)}]}}))
    ws = home / "proj" / "ws"
    write(ws / ".claude" / "commands" / "status-gold.md",
          'description: "O que falta no GOLD"\n---\n# /status-gold\nCorpo do gold\n')
    write(ws / ".claude" / "commands" / "plano.md", "---\ndescription: Plano do projeto\n---\nX\n")
    write(ws / ".claude" / "commands" / "Team" / "dev.md", "---\ndescription: Ativa dev\n---\nX\n")
    write(ws / ".claude" / "skills" / "crons" / "SKILL.md", "---\ndescription: Audita crons\n---\nX\n")
    repo = ws / "repo"
    (repo / ".git").mkdir(parents=True)
    write(repo / ".claude" / "commands" / "local.md", "---\ndescription: Local do repo\n---\nX\n")
    (repo / "sub").mkdir()
    return {"home": home, "ws": ws, "repo": repo, "sub": repo / "sub"}


def names(items):
    return {i["name"]: i for i in items}


# ---------------------------------------------------------------- lista

def test_global_only_without_a_folder(tree):
    got = names(skills.list_skills(None, home=tree["home"]))
    assert set(got) == {"humanizer", "plano", "grupo:interno", "meu-plugin:watch"}
    assert got["humanizer"]["description"] == "Tira cara de IA. Segunda linha."   # bloco `|` em 1 linha
    assert got["plano"]["description"] == "Faz plano"
    assert got["grupo:interno"]["description"] == "So titulo"                      # sem frontmatter: 1ª linha de texto
    assert all(i["source"] == "global" for i in got.values())
    assert "vazia" not in got                                                      # pasta sem SKILL.md


def test_project_skills_come_from_the_folder_and_every_ancestor_even_above_git(tree):
    got = names(skills.list_skills(str(tree["sub"]), home=tree["home"]))
    assert got["local"]["source"] == "projeto"
    assert got["status-gold"]["source"] == "projeto" and got["status-gold"]["description"] == "O que falta no GOLD"
    assert got["crons"]["source"] == "projeto" and got["Team:dev"]["source"] == "projeto"
    assert got["humanizer"]["source"] == "global"


def test_nearest_wins_on_a_repeated_name(tree):
    write(tree["repo"] / ".claude" / "commands" / "plano.md", "---\ndescription: Plano do repo\n---\nX\n")
    got = names(skills.list_skills(str(tree["sub"]), home=tree["home"]))
    assert got["plano"]["description"] == "Plano do repo" and got["plano"]["source"] == "projeto"
    got = names(skills.list_skills(str(tree["ws"]), home=tree["home"]))
    assert got["plano"]["description"] == "Plano do projeto"       # o do projeto vence o global
    got = names(skills.list_skills(None, home=tree["home"]))
    assert got["plano"]["source"] == "global"


def test_result_is_sorted_and_has_only_the_contract_fields(tree):
    items = skills.list_skills(str(tree["repo"]), home=tree["home"])
    assert [i["name"] for i in items] == sorted((i["name"] for i in items), key=str.lower)
    assert all(set(i) == {"name", "description", "source"} for i in items)


def test_home_claude_is_never_listed_as_a_project(tree):
    home = tree["home"]
    got = names(skills.list_skills(str(home / "algum" / "lugar"), home=home))
    assert got["humanizer"]["source"] == "global" and got["plano"]["source"] == "global"


def test_cache_is_short_and_clearable(tree, monkeypatch):
    home = tree["home"]
    assert "novo" not in names(skills.list_skills(None, home=home))
    write(home / ".claude" / "commands" / "novo.md", "# Novo\n")
    assert "novo" not in names(skills.list_skills(None, home=home))        # ainda no cache
    monkeypatch.setattr(skills, "CACHE_TTL", 0.0)
    assert "novo" in names(skills.list_skills(None, home=home))            # TTL vencido: relê


def test_broken_plugin_file_does_not_break_the_list(tree):
    write(tree["home"] / ".claude" / "plugins" / "installed_plugins.json", "{ nao json")
    assert "humanizer" in names(skills.list_skills(None, home=tree["home"]))


# ---------------------------------------------------------------- --add-dir

def test_add_dirs_are_the_ancestors_above_the_git_root_only(tree):
    assert skills.claude_add_dirs(str(tree["sub"]), home=tree["home"]) == [str(tree["ws"])]
    assert skills.claude_add_dirs(str(tree["repo"]), home=tree["home"]) == [str(tree["ws"])]


def test_no_add_dir_when_there_is_no_git_or_nothing_above(tree, tmp_path):
    assert skills.claude_add_dirs(str(tree["ws"]), home=tree["home"]) == []     # sem .git: o Claude sobe sozinho
    solo = tree["home"] / "solo"
    (solo / ".git").mkdir(parents=True)
    assert skills.claude_add_dirs(str(solo), home=tree["home"]) == []
    assert skills.claude_add_dirs("", home=tree["home"]) == []


def test_command_carries_add_dir_for_the_claude_backends(tree, monkeypatch):
    monkeypatch.setattr(skills, "claude_add_dirs", lambda folder, home=None: [str(tree["ws"])])
    chat = {"project_dir": str(tree["repo"]), "mode": "read"}
    for cls in (cli_backends.ClaudeCodeBackend, cli_backends.ClaudeCodeFccBackend):
        backend = cls("x", {"model": "m"})
        backend.executable = lambda: ["claude"]
        cmd = backend.command(chat)
        assert cmd[cmd.index("--add-dir") + 1] == str(tree["ws"])
        assert "--strict-mcp-config" in cmd


# ---------------------------------------------------------------- mcp por chat

def claude(cls=cli_backends.ClaudeCodeBackend):
    backend = cls("x", {"model": "sonnet"})
    backend.executable = lambda: ["claude"]
    return backend


def test_mcp_false_keeps_the_strict_flag_and_no_connector_tools():
    cmd = claude().command({"project_dir": "", "mode": "read", "mcp": False})
    assert "--strict-mcp-config" in cmd and "--allowedTools" not in cmd
    assert claude().command({"project_dir": "", "mode": "read"}) == cmd          # campo ausente = false


def test_mcp_true_drops_the_flag_and_allows_read_tools_only():
    cmd = claude().command({"project_dir": "", "mode": "read", "mcp": True})
    assert "--strict-mcp-config" not in cmd
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert allowed == list(cli_backends.MCP_READ_TOOLS)
    writes = {"create_file", "update_file", "share_file", "trash_file", "copy_file",
              "create", "update", "delete", "batch"}
    assert not [t for t in allowed if t.rsplit("__", 1)[1] in writes]
    assert "mcp__claude_ai_Google_Drive__list_recent_files" in allowed
    assert "mcp__claude_ai_Claude_Docs__read" in allowed
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob,Agent"                    # o modo continua


def test_mcp_true_in_edit_mode_merges_into_the_single_allowed_tools_flag():
    cmd = claude().command({"project_dir": "", "mode": "edit", "mcp": True})
    assert cmd.count("--allowedTools") == 1
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert allowed[0] == "Bash" and allowed[1:] == list(cli_backends.MCP_READ_TOOLS)


def test_fcc_route_ignores_mcp():
    cmd = claude(cli_backends.ClaudeCodeFccBackend).command({"project_dir": "", "mode": "read", "mcp": True})
    assert "--strict-mcp-config" in cmd and "--allowedTools" not in cmd


def test_stream_parser_accepts_connectors_only_when_the_chat_asked_for_them():
    init = {"session_id": "s", "model": "m", "mcp_servers": [{"name": "claude.ai Google Drive"}]}
    with pytest.raises(RuntimeError, match="MCP"):
        cli_backends._StreamParser("claude_code", ".")._init(init)
    cli_backends._StreamParser("claude_code", ".", allow_mcp=True)._init(init)


def test_chat_mcp_field_is_persisted_and_validated():
    chat = chats.new_chat("claude_code", "sonnet")
    assert chat["mcp"] is False
    assert chats.set_fields(chat["id"], mcp=True)["mcp"] is True
    assert chats.load(chat["id"])["mcp"] is True
    for bad in ("sim", 1, None):
        with pytest.raises(ValueError, match="mcp"):
            chats.set_fields(chat["id"], mcp=bad)
    assert chats.new_chat("claude_code", "sonnet", mcp=True)["mcp"] is True


# ---------------------------------------------------------------- API

@pytest.fixture
def live(tmp_path, tree, monkeypatch):
    monkeypatch.setattr(skills.Path, "home", classmethod(lambda cls: tree["home"]))
    logsetup.setup_logging()
    web = tmp_path / "web"
    web.mkdir()
    httpd = server.make_server(0, config=cfgmod.load_config(), web_dir=web)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


def call(httpd, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=15)
    try:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "Content-Length": str(len(data))} if data else {}
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def test_api_skills_lists_global_and_project_for_a_folder(live, tree):
    status, body = call(live, "GET", "/api/skills?dir=" + str(tree["repo"]))
    assert status == 200 and isinstance(body, list)
    got = names(body)
    assert got["humanizer"]["source"] == "global" and got["status-gold"]["source"] == "projeto"


def test_api_skills_without_dir_is_global_only(live):
    status, body = call(live, "GET", "/api/skills")
    assert status == 200 and {i["source"] for i in body} == {"global"}


def test_api_skills_refuses_the_same_folders_as_files(live, tree, tmp_path):
    secrets = tree["home"] / ".secrets"
    secrets.mkdir()
    for bad, word in ((secrets, "chaves"), (tmp_path / "nao-existe", "não existe")):
        status, body = call(live, "GET", "/api/skills?dir=" + str(bad))
        assert status == 400 and word in body["error"] and "'root'" not in body["error"]


def test_api_status_carries_the_mcp_warning_and_which_backends_support_it(live):
    status, body = call(live, "GET", "/api/status")
    assert status == 200
    assert "+~17 mil tokens por volta" in body["mcp_warning"] and "11/11" in body["mcp_warning"]
    assert "claude_code" in body["mcp_backends"] and "claude_code_fcc" not in body["mcp_backends"]


def test_api_create_and_patch_accept_mcp(live):
    status, chat = call(live, "POST", "/api/chats", {"backend": "claude_code", "mcp": True})
    assert status == 201 and chat["mcp"] is True
    status, chat = call(live, "PATCH", f"/api/chats/{chat['id']}", {"mcp": False})
    assert status == 200 and chat["mcp"] is False
    assert call(live, "PATCH", f"/api/chats/{chat['id']}", {"mcp": "sim"})[0] == 400


# ---------------------------------------------------------------- injeção em backends sem `/`

def test_expand_strips_frontmatter_and_fills_arguments(tree):
    text, name = skills.expand("/humanizer meu texto aqui", str(tree["repo"]), home=tree["home"])
    assert name == "humanizer"
    assert text.startswith("Siga estas instruções (skill /humanizer):")
    assert "Corpo meu texto aqui fim" in text and "allowed-tools" not in text and "$ARGUMENTS" not in text


def test_expand_appends_the_rest_when_the_skill_has_no_arguments_slot(tree):
    text, name = skills.expand("/status-gold só o canal", str(tree["repo"]), home=tree["home"])
    assert name == "status-gold" and "Corpo do gold" in text and text.endswith("Pedido do usuário: só o canal")
    assert "description:" not in text


def test_expand_leaves_unknown_names_and_plain_text_alone(tree):
    for message in ("/nao-existe oi", "oi /humanizer", "/etc/hosts", "texto"):
        assert skills.expand(message, None, home=tree["home"]) == (message, None)


class Echo(backends.Backend):
    def __init__(self, backend_id, cfg_):
        super().__init__(backend_id, cfg_)
        self.got = []

    def send(self, chat, text, system=None):
        self.got.append(backends.history_of(chat, text)[-1]["content"])
        yield {"type": "delta", "text": "ok"}
        yield {"type": "done", "text": "ok", "model": "m", "usage": {}, "backend": self.id}


def run_chain(backend_name, tree, monkeypatch, message):
    monkeypatch.setattr(skills.Path, "home", classmethod(lambda cls: tree["home"]))
    cfg = cfgmod.load_config()
    cfg["backends"][backend_name]["enabled"] = True
    fake = Echo(backend_name, cfg["backends"][backend_name])
    fake.available = lambda: (True, "")
    chat = chats.new_chat(backend_name, "m", project_dir=str(tree["repo"]))
    events = list(chain.run(chat["id"], message, config=cfg, backends={backend_name: fake}))
    return fake, events, chats.load(chat["id"])


def test_non_claude_backend_receives_the_skill_text_and_the_stream_says_so(tree, monkeypatch):
    fake, events, saved = run_chain("gemini", tree, monkeypatch, "/humanizer texto")
    assert fake.got[0].startswith("Siga estas instruções (skill /humanizer):")
    notice = [e for e in events if e["type"] == "notice"]
    assert len(notice) == 1 and notice[0]["kind"] == "skill"
    assert "/humanizer" in notice[0]["text"] and "gemini" in notice[0]["text"] and "podem não funcionar" in notice[0]["text"]
    assert saved["messages"][0]["content"] == "/humanizer texto"        # o histórico guarda o que ele digitou


def test_unknown_skill_goes_through_unchanged_without_notice(tree, monkeypatch):
    fake, events, _ = run_chain("gemini", tree, monkeypatch, "/nao-existe oi")
    assert fake.got[0] == "/nao-existe oi" and not [e for e in events if e["type"] == "notice"]


def test_claude_code_gets_the_slash_untouched(tree, monkeypatch):
    class ClaudeEcho(Echo):
        native_slash = True

    monkeypatch.setattr(skills.Path, "home", classmethod(lambda cls: tree["home"]))
    cfg = cfgmod.load_config()
    fake = ClaudeEcho("gemini", cfg["backends"]["gemini"])
    fake.available = lambda: (True, "")
    chat = chats.new_chat("gemini", "m", project_dir=str(tree["repo"]))
    events = list(chain.run(chat["id"], "/humanizer texto", config=cfg, backends={"gemini": fake}))
    assert fake.got[0] == "/humanizer texto" and not [e for e in events if e["type"] == "notice"]
    assert cli_backends.ClaudeCodeBackend.native_slash is True
