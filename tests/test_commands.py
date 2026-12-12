"""Comandos do `/` (Story 9.5): GET /api/commands por backend e pasta, a tabela estática e /clear, /compact."""
import http.client
import json
import threading
from pathlib import Path

import pytest

from cockpit import chats, commands, logsetup, server

WEB = Path(__file__).resolve().parent.parent / "web"


def by_name(items, name, source=None):
    hits = [i for i in items if i["name"] == name and (source is None or i["source"] == source)]
    assert hits, name
    return hits[0]


def write_skill(folder, name, description="faz algo"):
    path = folder / ".claude" / "skills" / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\ncorpo\n", encoding="utf-8")


# ---------------------------------------------------------------- a tabela estática

def test_table_has_the_measured_counts_and_no_duplicates():
    rows = commands.CLAUDE_BUILTINS
    names = [r[1] for r in rows]
    assert len(names) == len(set(names)) == 119  # 125 medidos - os 6 que o cockpit faz
    assert sum(1 for r in rows if r[3] == "passes") == 31 and sum(1 for r in rows if r[3] == "terminal") == 88
    assert not {n for n, _ in commands.COCKPIT_COMMANDS} & set(names)
    assert {n for n, _ in commands.COCKPIT_COMMANDS} == {"usage", "clear", "model", "cost", "context", "compact"}
    for section, name, desc, cls in rows:
        assert section in ("builtin", "skill") and cls in ("passes", "terminal") and desc.strip() and name == name.strip()
    assert commands.CLAUDE_CODE_VERSION == "2.1.322"


@pytest.mark.parametrize("name", ["reload-skills", "mcp", "effort", "goal", "skill-doctor", "reload-plugins"])
def test_commands_that_pass_in_p_are_listed_as_working_for_claude_code(name):
    items = commands.list_commands(is_claude_code=True)
    entry = by_name(items, name, "claude")
    assert entry["works"] is True and entry["why"] == ""


@pytest.mark.parametrize("name", ["status", "login", "config", "doctor", "help", "theme"])
def test_terminal_only_commands_are_gray(name):
    for claude in (True, False):
        items = commands.list_commands(is_claude_code=claude)
        hit = [i for i in items if i["name"] == name]
        if hit:  # `theme` pode não estar na tabela desta versão
            assert hit[0]["works"] is False and hit[0]["why"] in ("só no terminal", "só no Claude Code")
    assert by_name(commands.list_commands(is_claude_code=True), "status")["why"] == "só no terminal"


# ---------------------------------------------------------------- por backend

def test_non_claude_backend_grays_claude_commands_but_keeps_skills_and_cockpit(tmp_path):
    write_skill(tmp_path, "minha-skill")
    items = commands.list_commands(is_claude_code=False, folder=str(tmp_path), home=tmp_path / "vazio")
    for entry in items:
        if entry["source"] == "claude":
            assert entry["works"] is False and entry["why"] in ("só no Claude Code", "só no terminal")
    assert by_name(items, "mcp")["why"] == "só no Claude Code"
    assert by_name(items, "minha-skill")["works"] is True  # skill de arquivo: o cockpit injeta o texto
    assert by_name(items, "code-review")["works"] is False and by_name(items, "code-review")["why"] == "só no Claude Code"
    for name in ("usage", "clear", "model", "cost", "context", "compact"):
        assert by_name(items, name)["source"] == "cockpit" and by_name(items, name)["works"] is True


def test_claude_code_backend_lets_builtin_skills_through(tmp_path):
    items = commands.list_commands(is_claude_code=True, folder=str(tmp_path), home=tmp_path / "vazio")
    assert by_name(items, "code-review", "skill")["works"] is True
    assert by_name(items, "artifact-capabilities", "skill")["works"] is False  # não existe nesta instalação: respondida pelo modelo


def test_sections_come_in_order_claude_skills_cockpit(tmp_path):
    write_skill(tmp_path, "aaa-skill")
    items = commands.list_commands(is_claude_code=True, folder=str(tmp_path), home=tmp_path / "vazio")
    order = [i["source"] for i in items]
    assert order == sorted(order, key={"claude": 0, "skill": 1, "cockpit": 2}.get)
    for source in ("claude", "skill"):
        names = [i["name"].lower() for i in items if i["source"] == source and i.get("scope") != "x"]
        assert names == sorted(names)


# ---------------------------------------------------------------- por pasta

def test_project_skills_depend_on_the_folder(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    write_skill(a, "so-na-a", "descrição da A")
    home = tmp_path / "vazio"
    in_a = commands.list_commands(is_claude_code=True, folder=str(a), home=home)
    in_b = commands.list_commands(is_claude_code=True, folder=str(b), home=home)
    in_none = commands.list_commands(is_claude_code=True, folder=None, home=home)
    hit = by_name(in_a, "so-na-a")
    assert hit["source"] == "skill" and hit["description"] == "descrição da A" and hit["scope"] == "projeto"
    assert not [i for i in in_b if i["name"] == "so-na-a"] and not [i for i in in_none if i["name"] == "so-na-a"]


def test_skill_with_the_name_of_a_builtin_shows_both_with_the_source_clear(tmp_path):
    write_skill(tmp_path, "mcp", "meu mcp")
    items = commands.list_commands(is_claude_code=True, folder=str(tmp_path), home=tmp_path / "vazio")
    same = [i for i in items if i["name"] == "mcp"]
    assert {i["source"] for i in same} == {"claude", "skill"}
    assert by_name(items, "mcp", "skill")["why"] == "mesmo nome de um comando embutido do Claude Code"


def test_home_given_as_a_short_windows_path_still_counts_as_global(tmp_path):
    """skills.py: o `.claude` do home é global mesmo quando a pasta vem pelo caminho curto do Windows (ADMINI~1)."""
    import os
    from cockpit import skills
    home = tmp_path / "home_longo"
    (home / ".claude" / "skills" / "g").mkdir(parents=True)
    (home / ".claude" / "skills" / "g" / "SKILL.md").write_text("---\ndescription: g\n---\nx\n", encoding="utf-8")
    sub = home / "proj"
    sub.mkdir()
    skills.clear_cache()
    items = skills.list_skills(str(sub), home)
    assert [(i["name"], i["source"]) for i in items] == [("g", "global")]
    if os.name == "nt":
        import ctypes
        buf = ctypes.create_unicode_buffer(500)
        if ctypes.windll.kernel32.GetShortPathNameW(str(home), buf, 500) and buf.value.lower() != str(home).lower():
            skills.clear_cache()
            short_sub = Path(buf.value) / "proj"
            assert [(i["name"], i["source"]) for i in skills.list_skills(str(short_sub), home)] == [("g", "global")]


# ---------------------------------------------------------------- servidor

@pytest.fixture
def live():
    logsetup.setup_logging()
    httpd = server.make_server(0, web_dir=WEB)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def call(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read() or b"null")
    finally:
        conn.close()


def test_api_commands_by_backend_and_folder(live, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    write_skill(proj, "skill-da-pasta")
    claude = chats.new_chat("claude_code", "sonnet", project_dir=str(proj))
    codex = chats.new_chat("codex", "gpt", project_dir=str(proj))
    status, items = call(live, "GET", "/api/commands?chat=" + claude["id"])
    assert status == 200 and set(items[0]) >= {"name", "description", "source", "works", "why"}
    assert by_name(items, "mcp")["works"] is True and by_name(items, "skill-da-pasta")["works"] is True
    status, items = call(live, "GET", "/api/commands?chat=" + codex["id"])
    assert by_name(items, "mcp")["works"] is False and by_name(items, "mcp")["why"] == "só no Claude Code"
    assert by_name(items, "skill-da-pasta")["works"] is True
    assert call(live, "GET", "/api/commands?chat=nao-existe")[0] == 404
    assert call(live, "GET", "/api/commands")[0] == 200
    assert call(live, "POST", "/api/commands", {})[0] == 405


def fill(chat_id, n=2):
    for i in range(n):
        chats.append_message(chat_id, "user", f"pergunta {i}", backend="claude_code", model="sonnet")
        chats.append_message(chat_id, "assistant", f"resposta {i}", backend="claude_code", model="sonnet",
                             tokens={"input": 10, "output": 5})


def test_clear_starts_a_new_conversation_and_archives_the_old_one(live, tmp_path):
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(tmp_path), mode="edit", pane=2)
    chat_id = chat["id"]
    fill(chat_id)
    chats.set_fields(chat_id, cli_session={"claude": "sessao-antiga"}, title="Meu assunto")
    before = {c["id"] for c in chats.list_chats()}
    status, out = call(live, "POST", f"/api/chats/{chat_id}/command", {"name": "clear"})
    assert status == 200
    new = out["chat"]
    assert new["id"] == chat_id and new["messages"] == [] and new["cli_session"] == {} and new["title"] is None
    assert (new["backend"], new["model"], new["mode"], new["pane"], new["project_dir"]) == ("claude_code", "sonnet", "edit", 2, str(tmp_path))
    assert chats.load(chat_id)["messages"] == []
    archived = chats.load(out["archived"])
    assert out["archived"] not in before and archived["pane"] is None
    assert len(archived["messages"]) == 4 and archived["cli_session"] == {"claude": "sessao-antiga"}
    assert archived["title"].startswith("(antes do /clear) Meu assunto") and archived["mode"] == "edit"


def test_compact_replaces_the_history_with_a_summary_and_a_fresh_session(live, tmp_path):
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(tmp_path))
    fill(chat["id"], 3)
    chats.set_fields(chat["id"], cli_session={"claude": "velha"})
    status, out = call(live, "POST", f"/api/chats/{chat['id']}/command", {"name": "compact"})
    assert status == 200
    new = out["chat"]
    assert new["cli_session"] == {} and len(new["messages"]) == 2
    first, second = new["messages"]
    assert first["role"] == "user" and "resumo da conversa" in first["content"]
    for text in ("pergunta 0", "resposta 2"):
        assert text in first["content"]
    assert second["role"] == "assistant" and second["backend"] == "cockpit" and "6 mensagem" in second["content"]
    assert len(chats.load(out["archived"])["messages"]) == 6
    # o resumo é o contexto da sessão nova: o CLI sem sessão o recebe na frente da próxima mensagem
    from cockpit import handoff
    pending = handoff.unseen_by(new, "claude_code", "claude")
    assert "resumo da conversa" in handoff.build_summary(pending, handoff.sources_of(pending, "claude_code"))


def test_empty_conversation_and_bad_names_are_refused_without_creating_chats(live, tmp_path):
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(tmp_path))
    before = len(chats.list_chats())
    assert call(live, "POST", f"/api/chats/{chat['id']}/command", {"name": "clear"})[0] == 409
    assert call(live, "POST", f"/api/chats/{chat['id']}/command", {"name": "compact"})[0] == 409
    assert call(live, "POST", f"/api/chats/{chat['id']}/command", {"name": "usage"})[0] == 404
    assert call(live, "POST", f"/api/chats/{chat['id']}/command", {})[0] == 404
    assert call(live, "POST", "/api/chats/nao-existe/command", {"name": "clear"})[0] == 404
    assert call(live, "GET", f"/api/chats/{chat['id']}/command")[0] == 405
    assert len(chats.list_chats()) == before


def test_clear_closes_the_memory_but_a_memory_failure_does_not_stop_it(tmp_path):
    chat = chats.new_chat("claude_code", "sonnet", project_dir=str(tmp_path))
    fill(chat["id"], 1)
    chats.update_memory(chat["id"], state="on", recorded_n=2, session=1, open=True)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("ai-memory fora do ar")

    out = commands.run_chat_command("clear", chat["id"], close_memory=boom)
    assert calls == [1] and out["chat"]["messages"] == [] and out["chat"]["memory"] is None  # sessão de memória nova
    assert chats.load(out["archived"])["memory"]["recorded_n"] == 2  # a cópia guarda o estado antigo


def test_run_chat_command_unknown_name():
    with pytest.raises(commands.CommandError) as info:
        commands.run_chat_command("usage", "x")
    assert info.value.status == 404
