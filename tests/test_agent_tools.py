"""Ferramentas dos backends HTTP (Story 9.6): travas, cada ferramenta, o laço com modelo simulado
(chama, erra argumento, bate o teto, Parar no meio) e a integração com a cadeia. Sem rede."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import agent_tools, backends, chain, chats, config as cfgmod, files, handoff, keys, procs
from cockpit.backends import Unavailable

IS_WINDOWS = os.name == "nt"


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def proj(tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    return folder


def make_session(proj, mode="edit", approve=None, **extra):
    return agent_tools.Session(str(proj), chat_id="c1", mode=mode, approve=approve, **extra)


def run_tool(session, name, **args):
    return session.execute(name, args)


# ------------------------------------------------------------------ esquema e modos

def test_eight_tools_in_edit_and_ask_three_in_read(proj):
    for mode in ("edit", "ask"):
        assert [t["name"] for t in make_session(proj, mode).schemas()] == [
            "ler_arquivo", "listar_pasta", "buscar_texto", "escrever_arquivo", "editar_trecho",
            "mover_renomear", "apagar", "executar_comando"]
    assert [t["name"] for t in make_session(proj, "read").schemas()] == ["ler_arquivo", "listar_pasta", "buscar_texto"]


def test_schemas_are_compact_for_groq(proj):
    import json
    assert len(json.dumps(make_session(proj).schemas(), ensure_ascii=False)) < 3200  # spike: ~2,6 KB = 722 tokens


def test_read_mode_refuses_write_tools_even_when_the_model_insists(proj):
    session = make_session(proj, "read")
    for name, args in (("escrever_arquivo", {"caminho": "a.txt", "conteudo": "x"}),
                       ("executar_comando", {"comando": "echo oi"}), ("apagar", {"caminho": "a.txt"})):
        out = session.execute(name, args)
        assert not out.ok and "só ler" in out.text
    assert not (proj / "a.txt").exists()


def test_unknown_tool_and_provider_reported_argument_error(proj):
    session = make_session(proj)
    assert "ferramenta desconhecida" in session.execute("formatar_disco", {}).text
    out = session.execute("ler_arquivo", {}, error="argumentos não são JSON válido")
    assert not out.ok and "JSON" in out.text


def test_missing_and_wrong_typed_arguments_are_errors_not_exceptions(proj):
    session = make_session(proj)
    assert "falta o argumento 'caminho'" in run_tool(session, "ler_arquivo").text
    assert "deve ser texto" in run_tool(session, "ler_arquivo", caminho=5).text
    assert "inteiro" in run_tool(session, "ler_arquivo", caminho="a", inicio=-3).text
    assert "true ou false" in run_tool(session, "editar_trecho", caminho="a", antigo="x", novo="y", todas="talvez").text


# ------------------------------------------------------------------ travas (as do files.py)

@pytest.mark.parametrize("rel", ["../fora.txt", "..\\fora.txt", "a/../../fora.txt", "C:/Windows/win.ini",
                                 "C:\\x.txt", "/etc/passwd", "con.txt", "a:b", "x/../.."])
def test_paths_outside_the_folder_are_refused_by_every_tool(proj, rel):
    session = make_session(proj)
    for name, args in (("ler_arquivo", {"caminho": rel}), ("listar_pasta", {"caminho": rel}),
                       ("buscar_texto", {"texto": "x", "caminho": rel}),
                       ("escrever_arquivo", {"caminho": rel, "conteudo": "x"}),
                       ("editar_trecho", {"caminho": rel, "antigo": "a", "novo": "b"}),
                       ("mover_renomear", {"de": rel, "para": "ok.txt"}),
                       ("mover_renomear", {"de": "ok.txt", "para": rel}), ("apagar", {"caminho": rel})):
        out = session.execute(name, args)
        assert not out.ok and out.text.startswith("ERRO"), (name, rel, out.text)
    assert not (proj.parent / "fora.txt").exists()


def test_the_secrets_folder_is_off_limits_by_path_and_by_command(proj, home):
    secrets = home / ".secrets"
    secrets.mkdir()
    (secrets / "gemini.key").write_bytes(b"super-secret-0123456789")
    session = make_session(proj)
    assert not run_tool(session, "ler_arquivo", caminho=str(secrets / "gemini.key")).ok
    out = run_tool(session, "executar_comando", comando="Get-Content ~/.secrets/gemini.key")
    assert not out.ok and "chaves" in out.text
    # a project folder inside ~/.secrets is not accepted at all
    with pytest.raises(files.FileError):
        agent_tools.Session(str(secrets), chat_id="c", mode="edit")


def test_disk_root_and_missing_folder_do_not_make_a_session(tmp_path):
    for bad in ("C:\\" if IS_WINDOWS else "/", str(tmp_path / "nao-existe"), "relativo", ""):
        with pytest.raises(files.FileError):
            agent_tools.Session(bad, chat_id="c", mode="edit")


@pytest.mark.skipif(not IS_WINDOWS, reason="junção do Windows")
def test_junction_pointing_outside_is_refused(proj, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "segredo.txt").write_text("fora", encoding="utf-8")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(proj / "ponte"), str(outside)], check=True, capture_output=True)
    session = make_session(proj)
    assert "fora da pasta" in run_tool(session, "ler_arquivo", caminho="ponte/segredo.txt").text
    assert "fora da pasta" in run_tool(session, "escrever_arquivo", caminho="ponte/novo.txt", conteudo="x").text
    assert not (outside / "novo.txt").exists()
    assert "segredo" not in run_tool(session, "buscar_texto", texto="fora").text


def test_file_with_a_known_key_is_read_masked_and_never_written(proj):
    keys.register_secret("sk-LIVE-0123456789abcdef")
    target = proj / "env.txt"
    target.write_text("TOKEN=sk-LIVE-0123456789abcdef\nA=1\n", encoding="utf-8")
    session = make_session(proj)
    read = run_tool(session, "ler_arquivo", caminho="env.txt")
    assert "sk-LIVE" not in read.text and "***" in read.text and "chave conhecida" in read.text
    assert "sk-LIVE" not in run_tool(session, "buscar_texto", texto="TOKEN").text
    assert "chave conhecida" in run_tool(session, "escrever_arquivo", caminho="env.txt", conteudo="x").text
    assert "chave conhecida" in run_tool(session, "editar_trecho", caminho="env.txt", antigo="A=1", novo="A=2").text
    assert target.read_text(encoding="utf-8").startswith("TOKEN=sk-LIVE")


# ------------------------------------------------------------------ leitura

def test_read_list_and_search(proj):
    (proj / "sub").mkdir()
    (proj / "sub" / "a.py").write_text("um\nDois dois\ntres\n", encoding="utf-8")
    (proj / "b.txt").write_text("Dois\n", encoding="utf-8")
    (proj / "node_modules").mkdir()
    (proj / "node_modules" / "x.js").write_text("dois", encoding="utf-8")
    (proj / "bin.dat").write_bytes(b"\x00\x01dois")
    session = make_session(proj, "read")
    out = run_tool(session, "ler_arquivo", caminho="sub/a.py")
    assert out.ok and out.text == "um\nDois dois\ntres"
    assert out.event == {"type": "tool", "name": "Read", "file": str(proj.resolve() / "sub" / "a.py"), "detail": None}
    part = run_tool(session, "ler_arquivo", caminho="sub/a.py", inicio=2, limite=1)
    assert part.text.startswith("Dois dois") and "linhas 2-2 de 3" in part.text
    assert not run_tool(session, "ler_arquivo", caminho="bin.dat").ok
    assert "é uma pasta" in run_tool(session, "ler_arquivo", caminho="sub").text
    listing = run_tool(session, "listar_pasta").text
    assert "sub/" in listing and "b.txt  (" in listing and "node_modules" not in listing
    found = run_tool(session, "buscar_texto", texto="dois").text.splitlines()
    assert found == ["b.txt:1: Dois", "sub/a.py:2: Dois dois"]
    only_py = run_tool(session, "buscar_texto", texto="dois", arquivos="*.py").text
    assert only_py == "sub/a.py:2: Dois dois"
    assert run_tool(session, "buscar_texto", texto="inexistente").text == "(nenhum resultado)"
    assert run_tool(session, "listar_pasta", caminho="b.txt").ok is False


def test_big_read_is_cut_with_a_note(proj):
    (proj / "big.txt").write_text("linha\n" * 5000, encoding="utf-8")
    out = run_tool(make_session(proj, "read", config={"agent": {"result_chars": 1000}}), "ler_arquivo", caminho="big.txt")
    assert len(out.text) < 1200 and "cortado em 1000" in out.text


# ------------------------------------------------------------------ escrita (e o gancho de aprovação)

def test_write_creates_parents_and_replaces_with_diff_to_the_hook(proj):
    asked = []
    session = make_session(proj, approve=lambda *a: asked.append(a) or "allow")
    made = run_tool(session, "escrever_arquivo", caminho="pkg/mod/app.py", conteudo="print(1)\n")
    assert made.ok and (proj / "pkg" / "mod" / "app.py").read_text(encoding="utf-8") == "print(1)\n"
    assert made.event == {"type": "tool", "name": "Write", "file": str(proj.resolve() / "pkg" / "mod" / "app.py"), "detail": None}
    assert asked[0][:2] == ("write", "pkg/mod/app.py") and "criar" in asked[0][2]
    again = run_tool(session, "escrever_arquivo", caminho="pkg/mod/app.py", conteudo="print(2)\n")
    assert again.ok and "substituiu" in again.text
    action, target, detail, diff = asked[1]
    assert action == "write" and "-print(1)" in diff and "+print(2)" in diff
    assert session.changed and session.steps[0].startswith("criou pkg/mod/app.py")


def test_deny_leaves_everything_untouched_and_tells_the_model(proj):
    (proj / "a.txt").write_text("a", encoding="utf-8")
    session = make_session(proj, "ask", approve=lambda *a: "deny")
    for name, args in (("escrever_arquivo", {"caminho": "a.txt", "conteudo": "novo"}),
                       ("editar_trecho", {"caminho": "a.txt", "antigo": "a", "novo": "b"}),
                       ("mover_renomear", {"de": "a.txt", "para": "b.txt"}), ("apagar", {"caminho": "a.txt"}),
                       ("executar_comando", {"comando": "echo oi > feito.txt"})):
        out = session.execute(name, args)
        assert not out.ok and "o dono negou" in out.text, name
    assert (proj / "a.txt").read_text(encoding="utf-8") == "a" and not (proj / "feito.txt").exists()
    assert not session.changed


def test_the_hook_is_the_single_entry_for_writes_and_reads_never_ask(proj):
    (proj / "a.txt").write_text("conteudo", encoding="utf-8")
    seen = []
    session = make_session(proj, "ask", approve=lambda action, *a: seen.append(action) or "allow")
    for name, args in (("ler_arquivo", {"caminho": "a.txt"}), ("listar_pasta", {}), ("buscar_texto", {"texto": "c"})):
        session.execute(name, args)
    assert seen == []
    monkey_calls = []
    session.execute("escrever_arquivo", {"caminho": "n.txt", "conteudo": "1"})
    session.execute("editar_trecho", {"caminho": "n.txt", "antigo": "1", "novo": "2"})
    session.execute("mover_renomear", {"de": "n.txt", "para": "m.txt"})
    session.execute("executar_comando", {"comando": "echo oi"})
    assert seen == ["write", "edit", "move", "command"] and monkey_calls == []


def test_a_broken_hook_denies_instead_of_allowing(proj):
    def boom(*a):
        raise RuntimeError("quebrou")
    out = make_session(proj, "ask", approve=boom).execute("escrever_arquivo", {"caminho": "a.txt", "conteudo": "x"})
    assert not out.ok and not (proj / "a.txt").exists()
    garbage = make_session(proj, "ask", approve=lambda *a: "talvez")
    assert not garbage.execute("escrever_arquivo", {"caminho": "a.txt", "conteudo": "x"}).ok


def test_allow_always_answer_also_allows(proj):
    session = make_session(proj, "ask", approve=lambda *a: "allow_always")
    assert run_tool(session, "escrever_arquivo", caminho="a.txt", conteudo="x").ok


def test_edit_snippet_unique_many_missing_and_crlf(proj):
    (proj / "a.py").write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    session = make_session(proj)
    many = run_tool(session, "editar_trecho", caminho="a.py", antigo="x = 1", novo="x = 9")
    assert not many.ok and "2 vezes" in many.text
    assert run_tool(session, "editar_trecho", caminho="a.py", antigo="zzz", novo="q").text.startswith("ERRO: o trecho")
    assert "vazio" in run_tool(session, "editar_trecho", caminho="a.py", antigo="", novo="q").text
    one = run_tool(session, "editar_trecho", caminho="a.py", antigo="y = 2", novo="y = 3")
    assert one.ok and one.event["name"] == "Edit"
    every = run_tool(session, "editar_trecho", caminho="a.py", antigo="x = 1", novo="x = 9", todas=True)
    assert every.ok and (proj / "a.py").read_text(encoding="utf-8") == "x = 9\ny = 3\nx = 9\n"
    assert not run_tool(session, "editar_trecho", caminho="falta.py", antigo="a", novo="b").ok
    (proj / "win.txt").write_bytes(b"um\r\ndois\r\ntres\r\n")
    crlf = run_tool(session, "editar_trecho", caminho="win.txt", antigo="um\ndois", novo="UM\nDOIS")
    assert crlf.ok and (proj / "win.txt").read_bytes() == b"UM\r\nDOIS\r\ntres\r\n"


def test_edit_refuses_binary_and_directories(proj):
    (proj / "b.bin").write_bytes(b"\x00\xff\x00")
    (proj / "d").mkdir()
    session = make_session(proj)
    assert not run_tool(session, "editar_trecho", caminho="b.bin", antigo="a", novo="b").ok
    assert not run_tool(session, "escrever_arquivo", caminho="b.bin", conteudo="texto").ok
    assert "pasta" in run_tool(session, "escrever_arquivo", caminho="d", conteudo="x").text


def test_move_rename_never_overwrites_and_stays_inside(proj):
    (proj / "a.txt").write_text("a", encoding="utf-8")
    (proj / "b.txt").write_text("b", encoding="utf-8")
    session = make_session(proj)
    assert "já existe" in run_tool(session, "mover_renomear", de="a.txt", para="b.txt").text
    assert (proj / "b.txt").read_text(encoding="utf-8") == "b"
    assert not run_tool(session, "mover_renomear", de="falta.txt", para="c.txt").ok
    ok = run_tool(session, "mover_renomear", de="a.txt", para="novo/dir/c.txt")
    assert ok.ok and (proj / "novo" / "dir" / "c.txt").read_text(encoding="utf-8") == "a" and not (proj / "a.txt").exists()
    assert "raiz" in run_tool(session, "mover_renomear", de="", para="x").text


def test_delete_goes_to_the_recycle_bin_function_never_unlinks(proj, monkeypatch):
    sent = []
    monkeypatch.setattr(agent_tools, "recycle", lambda path: sent.append(Path(path)))
    (proj / "a.txt").write_text("a", encoding="utf-8")
    session = make_session(proj)
    out = run_tool(session, "apagar", caminho="a.txt")
    assert out.ok and sent == [proj.resolve() / "a.txt"] and (proj / "a.txt").exists()  # só a Lixeira (simulada) mexe
    assert "raiz" in run_tool(session, "apagar", caminho="").text
    assert not run_tool(session, "apagar", caminho="nao-existe").ok

    def refuse(path):
        raise agent_tools.RecycleError("a Lixeira recusou (código 1); nada foi apagado")
    monkeypatch.setattr(agent_tools, "recycle", refuse)
    refused = run_tool(session, "apagar", caminho="a.txt")
    assert not refused.ok and "nada foi apagado" in refused.text and (proj / "a.txt").exists()


@pytest.mark.skipif(not IS_WINDOWS, reason="Lixeira do Windows")
def test_recycle_really_uses_the_windows_recycle_bin(proj):
    victim = proj / "para-a-lixeira-cockpit-teste.txt"
    victim.write_text("teste do cockpit (Story 9.6); pode esvaziar da Lixeira", encoding="utf-8")
    agent_tools.recycle(victim)
    assert not victim.exists()
    with pytest.raises(agent_tools.RecycleError):
        agent_tools.recycle(proj / "nao-existe.txt")


def test_source_has_no_permanent_delete_call():
    text = Path(agent_tools.__file__).read_text(encoding="utf-8")
    for banned in ("os.remove", "os.unlink", "shutil.rmtree", ".unlink(", "rmdir"):
        assert banned not in text


# ------------------------------------------------------------------ comando

pytestmark_cmd = pytest.mark.skipif(not IS_WINDOWS, reason="PowerShell do Windows")


@pytestmark_cmd
def test_command_runs_in_the_folder_reports_exit_code_and_stderr(proj):
    session = make_session(proj)
    out = run_tool(session, "executar_comando", comando="(Get-Location).Path; Write-Output 'olá ação'")
    assert out.ok and out.text.startswith("código de saída: 0") and str(proj.resolve()) in out.text and "olá ação" in out.text
    assert out.event == {"type": "tool", "name": "command", "file": None,
                         "detail": "(Get-Location).Path; Write-Output 'olá ação'"}
    bad = run_tool(session, "executar_comando", comando=f'& "{sys.executable}" -c "import sys; print(\'x\'); sys.exit(3)"')
    assert not bad.ok and "código de saída: 3" in bad.text
    err = run_tool(session, "executar_comando", comando=f'& "{sys.executable}" -c "import sys; sys.stderr.write(\'ruim\')"')
    assert "[stderr]" in err.text and "ruim" in err.text
    assert not run_tool(session, "executar_comando", comando="Get-Item nao-existe-xyz").ok  # cmdlet que falha = código 1


@pytestmark_cmd
def test_command_output_is_cut_head_and_tail(proj):
    session = make_session(proj, config={"agent": {"command_output_chars": 500}})
    out = run_tool(session, "executar_comando", comando="1..3000 | ForEach-Object { \"linha $_\" }")
    assert "linha 1\n" in out.text and "linha 3000" in out.text and "caracteres omitidos" in out.text
    assert len(out.text) < 900


@pytestmark_cmd
def test_command_timeout_kills_the_tree_by_pid(proj):
    session = make_session(proj)
    started = time.monotonic()
    out = run_tool(session, "executar_comando", comando=f'& "{sys.executable}" -c "import time; time.sleep(60)"', tempo=2)
    assert not out.ok and "passou de 2s" in out.text and time.monotonic() - started < 20
    assert procs.running("c1") == []


@pytestmark_cmd
def test_command_env_hides_secret_variables_and_masks_known_keys(proj, monkeypatch):
    monkeypatch.setenv("MINHA_API_KEY", "sk-from-env-0123456789")
    keys.register_secret("segredo-conhecido-9999")
    session = make_session(proj)
    out = run_tool(session, "executar_comando", comando="Write-Output \"[$env:MINHA_API_KEY]\"; Write-Output 'segredo-conhecido-9999'")
    assert "sk-from-env" not in out.text and "[]" in out.text and "segredo-conhecido" not in out.text and "***" in out.text


@pytestmark_cmd
def test_command_does_not_wait_on_stdin(proj):
    session = make_session(proj)
    out = run_tool(session, "executar_comando", comando=f'& "{sys.executable}" -c "print(repr(input()))" 2>&1; "fim"', tempo=20)
    assert "EOFError" in out.text and "fim" in out.text


def test_command_rules_empty_long_and_secrets(proj):
    session = make_session(proj)
    assert "vazio" in run_tool(session, "executar_comando", comando="  ").text
    assert "script" in run_tool(session, "executar_comando", comando="a" * 7000).text


@pytestmark_cmd
def test_stop_in_the_middle_of_a_command_kills_it_and_raises_cancelled(proj):
    cancel = agent_tools.begin("c1")
    session = make_session(proj, cancel=cancel)
    result = {}

    def work():
        try:
            session.execute("executar_comando", {"comando": f'& "{sys.executable}" -c "import time; time.sleep(60)"', "tempo": 60})
        except agent_tools.Cancelled as exc:
            result["cancelled"] = str(exc)
    thread = threading.Thread(target=work)
    thread.start()
    deadline = time.monotonic() + 20
    while not procs.running("c1") and time.monotonic() < deadline:
        time.sleep(0.05)
    pids = procs.running("c1")
    assert pids
    assert agent_tools.cancel("c1") and procs.kill_tag("c1") == 1   # o que o servidor faz no "Parar"
    thread.join(20)
    assert not thread.is_alive() and result == {"cancelled": "parado"}
    assert procs.running("c1") == [] and not procs.is_alive(pids[0])
    agent_tools.end("c1", cancel)


def test_cancel_registry_only_hits_the_current_run():
    old = agent_tools.begin("x")
    new = agent_tools.begin("x")
    agent_tools.end("x", old)               # um fim atrasado do pedido antigo não apaga o novo
    assert agent_tools.cancel("x") and new.is_set() and not old.is_set()
    agent_tools.end("x", new)
    assert agent_tools.cancel("x") is False


# ------------------------------------------------------------------ laço com modelo simulado

def compat_backend(tools=True, **cfg):
    return backends.make_backend("gemini", {"model": "m-gemini", "tools": tools, "key_file": "~/.secrets/gemini.key",
                                            "base_url": "https://x/v1", **cfg})


class ScriptedModel:
    """Substitui `layer.chat_route`: cada chamada devolve o próximo item do roteiro."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, provider, messages, **kwargs):
        self.calls.append({"provider": provider, "messages": [dict(m) for m in messages], **kwargs})
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(self)
        return item


def call(name, call_id="c1", **arguments):
    return {"id": call_id, "name": name, "arguments": arguments}


def turn(*calls, text="", usage=(10, 2)):
    return {"text": text, "model": "m-real", "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
            "tool_calls": list(calls), "assistant": {"role": "assistant", "n": len(calls)}}


def final(text, usage=(10, 2)):
    return {"text": text, "model": "m-real", "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
            "tool_calls": [], "assistant": {"role": "assistant", "content": text}}


@pytest.fixture
def gemini_key(home):
    secrets = home / ".secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "gemini.key").write_bytes(b"gemini-secret-0123456789")


def run_loop(proj, script, mode="edit", text="faça", monkeypatch=None, session=None, **cfg):
    backend = compat_backend()
    model = ScriptedModel(script)
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": mode}
    session = session or make_session(proj, mode, **cfg)
    events = [e for e in agent_tools.run_loop(backend, chat, text, None, session) if e["type"] != "status"]
    return events, model, session


def test_loop_calls_tools_returns_results_and_finishes(proj, gemini_key, monkeypatch):
    (proj / "dados.txt").write_text("a\n\nb\n", encoding="utf-8")
    script = [turn(call("ler_arquivo", "t1", caminho="dados.txt")),
              turn(call("escrever_arquivo", "t2", caminho="limpa.py", conteudo="print('ok')\n")),
              final("Pronto: criei limpa.py.", usage=(30, 5))]
    events, model, session = run_loop(proj, script, monkeypatch=monkeypatch)
    kinds = [e["type"] for e in events]
    assert kinds == ["tool", "tool", "delta", "done"]
    assert events[0]["name"] == "Read" and events[1]["name"] == "Write" and events[1]["summary"].startswith("criou limpa.py")
    done = events[-1]
    assert done["text"] == "Pronto: criei limpa.py." and done["backend"] == "gemini" and done["model"] == "m-real"
    assert done["usage"] == {"input_tokens": 50, "output_tokens": 9}          # soma das 3 voltas
    assert (proj / "limpa.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert [s.split()[0] for s in done["tools"]] == ["leu", "criou"]
    # 2ª chamada: a mensagem do assistente volta CRUA (Gemini exige a assinatura) e o resultado vai como `tool`
    second = model.calls[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["raw"] == {"role": "assistant", "n": 1}
    assert second[-2]["raw_for"] == "gemini" and second[-1] == {"role": "tool", "tool_call_id": "t1", "content": "a\n\nb"}
    assert [t["name"] for t in model.calls[0]["tools"]][:2] == ["ler_arquivo", "listar_pasta"]
    assert model.calls[0]["provider"] == "gemini" and model.calls[0]["model"] == "m-gemini"


def test_loop_argument_error_goes_back_to_the_model_and_counts_as_a_turn(proj, gemini_key, monkeypatch):
    bad = {"id": "b1", "name": "ler_arquivo", "arguments": {}, "error": "argumentos não são JSON válido"}
    script = [turn(bad), turn(call("ler_arquivo", "t2")), turn(call("formatar", "t3")), final("desisti")]
    events, model, _ = run_loop(proj, script, monkeypatch=monkeypatch)
    results = [m["content"] for c in model.calls[1:] for m in c["messages"] if m["role"] == "tool"]
    assert "ERRO: argumentos não são JSON válido" in results[0]
    assert any("falta o argumento 'caminho'" in r for r in results) and any("ferramenta desconhecida" in r for r in results)
    assert events[-1]["text"] == "desisti"
    assert [e["detail"].startswith("recusado") for e in events if e["type"] == "tool"] == [True, True, True]


def test_loop_stops_at_the_turn_ceiling_with_an_honest_summary(proj, gemini_key, monkeypatch):
    (proj / "a.txt").write_text("a", encoding="utf-8")
    script = [turn(call("ler_arquivo", f"t{i}", caminho="a.txt")) for i in range(10)]
    events, model, _ = run_loop(proj, script, monkeypatch=monkeypatch, config={"agent": {"max_turns": 3}})
    assert len(model.calls) == 3 and len(model.script) == 7                      # nunca chama a 4ª vez
    done = events[-1]
    assert done["type"] == "done" and "teto de 3 voltas" in done["text"] and "- leu a.txt" in done["text"]


def test_loop_stop_before_a_tool_runs_nothing(proj, gemini_key, monkeypatch):
    backend = compat_backend()
    cancel = threading.Event()
    session = make_session(proj, cancel=cancel)

    def stop_then_ask_for_a_write(model):
        cancel.set()                                       # "Parar" chega enquanto o modelo responde
        return turn(call("escrever_arquivo", "t1", caminho="nao.txt", conteudo="x"))
    model = ScriptedModel([stop_then_ask_for_a_write, final("nunca chega")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "edit"}
    with pytest.raises(agent_tools.Cancelled):
        list(agent_tools.run_loop(backend, chat, "faça", None, session))
    assert not (proj / "nao.txt").exists() and len(model.calls) == 1


def test_loop_stop_between_tools_skips_the_rest(proj, gemini_key, monkeypatch):
    backend = compat_backend()
    cancel = threading.Event()
    session = make_session(proj, cancel=cancel)
    model = ScriptedModel([turn(call("escrever_arquivo", "a", caminho="um.txt", conteudo="1"),
                                call("escrever_arquivo", "b", caminho="dois.txt", conteudo="2"))])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "edit"}
    gen = (e for e in agent_tools.run_loop(backend, chat, "faça", None, session) if e["type"] != "status")
    first = next(gen)                                      # o 1º passo já foi feito
    assert first["name"] == "Write" and (proj / "um.txt").exists()
    cancel.set()
    with pytest.raises(agent_tools.Cancelled):
        next(gen)
    assert not (proj / "dois.txt").exists()


def test_loop_claims_without_a_tool_get_one_nudge_then_a_visible_warning(proj, gemini_key, monkeypatch):
    script = [final("Pronto, criei o arquivo app.py."), final("Sim, criei sim.")]
    events, model, _ = run_loop(proj, script, monkeypatch=monkeypatch)
    assert len(model.calls) == 2 and "nenhuma ferramenta de escrita" in model.calls[1]["messages"][-1]["content"]
    text = events[-1]["text"]
    assert text.startswith("Sim, criei sim.") and agent_tools.NO_CLAIM_WARNING in text


def test_loop_claim_that_is_true_has_no_warning_and_read_mode_only_warns(proj, gemini_key, monkeypatch):
    events, model, _ = run_loop(proj, [turn(call("escrever_arquivo", "t", caminho="a.txt", conteudo="1")),
                                       final("Criei a.txt.")], monkeypatch=monkeypatch)
    assert events[-1]["text"] == "Criei a.txt." and len(model.calls) == 2
    events, model, _ = run_loop(proj, [final("Eu criei o arquivo.")], mode="read", monkeypatch=monkeypatch)
    assert len(model.calls) == 1 and agent_tools.NO_CLAIM_WARNING in events[-1]["text"]
    plain, _, _ = run_loop(proj, [final("O arquivo tem 3 linhas.")], monkeypatch=monkeypatch)
    assert plain[-1]["text"] == "O arquivo tem 3 linhas."


def test_loop_model_that_stops_without_text_after_working_does_not_redo_everything(proj, gemini_key, monkeypatch):
    script = [turn(call("escrever_arquivo", "t", caminho="a.txt", conteudo="1")), Unavailable("chat_incomplete")]
    events, _, _ = run_loop(proj, script, monkeypatch=monkeypatch)
    assert events[-1]["type"] == "done" and "- criou a.txt" in events[-1]["text"]
    with pytest.raises(Unavailable):                      # sem trabalho feito, o erro segue para a cadeia trocar
        run_loop(proj, [Unavailable("chat_incomplete")], monkeypatch=monkeypatch)


def test_loop_other_unavailable_errors_propagate_to_the_chain(proj, gemini_key, monkeypatch):
    script = [turn(call("escrever_arquivo", "t", caminho="a.txt", conteudo="1")), Unavailable("chat_http_429")]
    with pytest.raises(Unavailable, match="chat_http_429"):
        run_loop(proj, script, monkeypatch=monkeypatch)
    assert (proj / "a.txt").exists()                      # o que já foi feito fica (e vai no resumo da troca)


def test_loop_shrinks_old_tool_results_to_fit_the_provider_limit(proj, gemini_key, monkeypatch):
    (proj / "grande.txt").write_text("x" * 4000, encoding="utf-8")
    backend = compat_backend(max_request_tokens=3000, max_output_tokens=500)
    model = ScriptedModel([turn(call("ler_arquivo", "t1", caminho="grande.txt")),
                           turn(call("ler_arquivo", "t2", caminho="grande.txt")), final("ok")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    events = list(agent_tools.run_loop(backend, chat, "leia", None, make_session(proj, "read")))
    assert events[-1]["type"] == "done"
    third = model.calls[2]["messages"]
    tool_texts = [m["content"] for m in third if m["role"] == "tool"]
    assert "resultado cortado" in tool_texts[0] and len(tool_texts[1]) == 4000   # só o antigo encolhe


def test_loop_a_single_huge_result_is_cut_instead_of_failing(proj, gemini_key, monkeypatch):
    (proj / "enorme.txt").write_text("y" * 20000, encoding="utf-8")
    backend = compat_backend(max_request_tokens=4000, max_output_tokens=500)
    model = ScriptedModel([turn(call("ler_arquivo", "t1", caminho="enorme.txt")), final("ok")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    events = list(agent_tools.run_loop(backend, chat, "leia", None, make_session(proj, "read")))
    assert events[-1]["type"] == "done" and "cortado para caber" in model.calls[1]["messages"][-1]["content"]


def test_loop_already_shrunk_results_still_too_big_gives_up_instead_of_spinning(proj, gemini_key, monkeypatch):
    # 11/11: Groq (8000) com vários resultados já cortados e ainda acima do teto recortava o mesmo
    # resultado para sempre (corte + aviso > SHRUNK_CHARS + 60) e travava o servidor a 100% de CPU
    (proj / "grande.txt").write_text("x" * 4000, encoding="utf-8")
    backend = compat_backend(max_request_tokens=900, max_output_tokens=200)
    script = [turn(call("ler_arquivo", f"t{i}", caminho="grande.txt")) for i in range(8)] + [final("ok")]
    monkeypatch.setattr(backends.layer, "chat_route", ScriptedModel(script))
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    done = threading.Event()
    box = {}

    def go():
        try:
            box["events"] = list(agent_tools.run_loop(backend, chat, "leia", None, make_session(proj, "read")))
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        done.set()
    threading.Thread(target=go, daemon=True).start()
    assert done.wait(10), "o laço de encolher travou"
    assert isinstance(box.get("error"), Unavailable) and str(box["error"]) == backends.REQUEST_TOO_LARGE


def test_loop_too_big_even_after_shrinking_is_request_too_large(proj, gemini_key, monkeypatch):
    backend = compat_backend(max_request_tokens=300, max_output_tokens=500)
    monkeypatch.setattr(backends.layer, "chat_route", ScriptedModel([final("x")]))
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    with pytest.raises(Unavailable, match=backends.REQUEST_TOO_LARGE):
        list(agent_tools.run_loop(backend, chat, "oi", None, make_session(proj, "read")))


def test_loop_sends_the_chat_history_and_the_system_prompt_with_the_tools_listed(proj, gemini_key, monkeypatch):
    backend = compat_backend()
    model = ScriptedModel([final("ok")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "project_dir": str(proj), "mode": "edit",
            "messages": [{"role": "user", "content": "oi"}, {"role": "assistant", "content": "olá"}]}
    session = make_session(proj)
    list(agent_tools.run_loop(backend, chat, "agora", "SISTEMA", session))
    assert model.calls[0]["messages"] == [{"role": "user", "content": "oi"}, {"role": "assistant", "content": "olá"},
                                          {"role": "user", "content": "agora"}]
    assert model.calls[0]["system"] == "SISTEMA" and model.calls[0]["key"] == "gemini-secret-0123456789"
    assert "só ler" not in session.system_prompt() and str(proj.resolve()) in session.system_prompt()
    assert "só ler" in make_session(proj, "read").system_prompt()


# ------------------------------------------------------------------ cadeia

@pytest.fixture
def cfg():
    return cfgmod.load_config()


@pytest.fixture
def all_keys(home):
    secrets = home / ".secrets"
    secrets.mkdir(exist_ok=True)
    for backend_id, cfg_ in cfgmod.load_config()["backends"].items():
        if "key_file" in cfg_:
            (secrets / cfg_["key_file"].split("/")[-1]).write_bytes(f"secret-{backend_id}-0123456789".encode())


@pytest.fixture
def real_backends(cfg, all_keys):
    return backends.load_backends(cfg)


def routes_model(monkeypatch, per_provider):
    """chat_route simulado por provedor: {id: ScriptedModel}."""
    def route(provider, messages, **kwargs):
        return per_provider[provider](provider, messages, **kwargs)
    monkeypatch.setattr(backends.layer, "chat_route", route)


def go(chat_id, table, cfg, text="faça", approver=None):
    return list(chain.run(chat_id, text, config=cfg, backends=table, approver=approver))


def new_chat(proj, backend="gemini", mode="edit", **extra):
    return chats.new_chat(backend, backends_model(backend), project_dir=str(proj) if proj else None, mode=mode, **extra)["id"]


def backends_model(backend):
    return cfgmod.load_config()["backends"][backend]["model"]


def test_shipped_config_flags_match_the_spike():
    cfg_ = cfgmod.load_config()["backends"]
    assert {b: cfg_[b]["tools"] for b in ("gemini", "groq", "anthropic", "api", "nvidia", "openrouter", "fcc")} == {
        "gemini": True, "groq": True, "anthropic": True, "api": True, "nvidia": False, "openrouter": False, "fcc": False}
    assert [cfg_[b]["model"] for b in ("nvidia", "openrouter")] == ["nvidia/nemotron-3-ultra-550b-a55b",
                                                                    "nvidia/nemotron-3-ultra-550b-a55b:free"]
    table = backends.load_backends(cfgmod.load_config())
    assert table["gemini"].tools and not table["nvidia"].tools and table["claude_code"].tools and table["codex"].tools


def test_chain_emits_claude_code_shaped_tool_events_and_stores_the_steps(real_backends, cfg, proj, monkeypatch):
    model = ScriptedModel([turn(call("escrever_arquivo", "t1", caminho="app.js", conteudo="1")),
                           turn(call("executar_comando", "t2", comando="echo oi")), final("Feito.")])
    routes_model(monkeypatch, {"gemini": model})
    cid = new_chat(proj)
    events = go(cid, real_backends, cfg)
    tools = [e for e in events if e["type"] == "tool"]
    assert tools[0] == {"type": "tool", "name": "Write", "file": str(proj.resolve() / "app.js"), "detail": None}
    if IS_WINDOWS:
        assert tools[1] == {"type": "tool", "name": "command", "file": None, "detail": "echo oi"}
    assert events[-1]["type"] == "done" and events[-1]["text"] == "Feito." and "summary" not in tools[0]
    saved = chats.load(cid)["messages"][-1]
    assert saved["backend"] == "gemini" and saved["content"] == "Feito." and saved["tools"][0] == "criou app.js (1 linhas)"
    assert (proj / "app.js").read_text(encoding="utf-8") == "1"


def test_chain_read_mode_offers_only_read_tools_and_no_notice(real_backends, cfg, proj, monkeypatch):
    seen = []
    model = ScriptedModel([lambda m: seen.append([t["name"] for t in m.calls[-1]["tools"]]) or final("ok")])
    routes_model(monkeypatch, {"gemini": model})
    events = go(new_chat(proj, mode="read"), real_backends, cfg)
    assert seen == [["ler_arquivo", "listar_pasta", "buscar_texto", "delegar"]] and "notice" not in [e["type"] for e in events]
    assert "só ler" in model.calls[0]["system"]


def test_chain_ask_mode_offers_everything_like_edit(real_backends, cfg, proj, monkeypatch):
    asked = []
    model = ScriptedModel([turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="1")), final("ok")])
    routes_model(monkeypatch, {"gemini": model})
    events = go(new_chat(proj, mode="ask"), real_backends, cfg, approver=lambda *a: asked.append(a[:2]) or "allow")
    assert len(model.calls[0]["tools"]) == 9 and asked == [("write", "a.txt")] and events[-1]["type"] == "done"


def test_chain_approver_denial_reaches_the_model(real_backends, cfg, proj, monkeypatch):
    model = ScriptedModel([turn(call("escrever_arquivo", "t1", caminho="a.txt", conteudo="1")), final("Não consegui; o dono negou.")])
    routes_model(monkeypatch, {"gemini": model})
    go(new_chat(proj, mode="ask"), real_backends, cfg, approver=lambda *a: "deny")
    assert "o dono negou" in [m for m in model.calls[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert not (proj / "a.txt").exists()


def test_chain_edit_mode_prefers_tool_backends_and_announces_leaving_a_chat_only_one(real_backends, cfg, proj, monkeypatch):
    routes_model(monkeypatch, {"gemini": ScriptedModel([final("de gemini")])})
    cid = new_chat(proj, backend="nvidia")
    events = go(cid, real_backends, cfg)
    kinds = [e["type"] for e in events]
    assert kinds[:2] == ["fallback", "delta"] or "fallback" in kinds
    fallback = next(e for e in events if e["type"] == "fallback")
    assert (fallback["from"], fallback["to"], fallback["reason"]) == ("nvidia", "gemini", chain.REASON_NO_TOOLS)
    assert events[-1]["backend"] == "gemini" and "notice" not in kinds
    # em "só ler" a ordem de sempre vale (o escolhido responde, sem aviso)
    routes_model(monkeypatch, {"nvidia": ScriptedModel([final("de nvidia")])})
    plain = go(new_chat(proj, backend="nvidia", mode="read"), real_backends, cfg)
    assert plain[-1]["backend"] == "nvidia" and "fallback" not in [e["type"] for e in plain]


def test_chain_warns_before_answering_when_only_chat_only_backends_remain(real_backends, cfg, proj, monkeypatch):
    for bid in ("gemini", "groq", "anthropic", "api", "claude_code", "codex", "claude_code_fcc", "fcc", "openrouter"):
        real_backends[bid].cfg["enabled"] = False
    seen = []
    nv = ScriptedModel([lambda m: seen.append(m.calls[-1].get("tools", "sem tools")) or final("só conversa")])
    routes_model(monkeypatch, {"nvidia": nv})
    cid = new_chat(proj, backend="nvidia")
    events = go(cid, real_backends, cfg, text="crie app.py")
    notice = next(e for e in events if e["type"] == "notice")
    assert notice["kind"] == "no_tools" and "este modelo não edita arquivos (nvidia)" in notice["text"]
    assert [e["type"] for e in events].index("notice") < [e["type"] for e in events].index("delta")
    assert seen == ["sem tools"] and agent_tools.NO_TOOLS_PROMPT in nv.calls[0]["system"]
    assert "Nunca diga que criou" in nv.calls[0]["system"] and events[-1]["type"] == "done"
    assert not [e for e in events if e["type"] == "tool"]


def test_chain_no_project_folder_means_no_tools_and_a_notice_in_edit_mode(real_backends, cfg, monkeypatch):
    model = ScriptedModel([final("ok")])
    routes_model(monkeypatch, {"gemini": model})
    events = go(new_chat(None), real_backends, cfg)
    assert any(e["type"] == "notice" and "pasta do projeto" in e["text"] for e in events)
    assert "tools" not in model.calls[0]
    read = ScriptedModel([final("ok")])
    routes_model(monkeypatch, {"gemini": read})
    assert "notice" not in [e["type"] for e in go(new_chat(None, mode="read"), real_backends, cfg)]


def test_chain_switch_in_the_middle_hands_the_done_steps_to_the_next_model(real_backends, cfg, proj, monkeypatch):
    gem = ScriptedModel([turn(call("escrever_arquivo", "t1", caminho="parte1.txt", conteudo="1")), Unavailable("chat_http_429")])
    groq = ScriptedModel([final("Terminei o resto.")])
    routes_model(monkeypatch, {"gemini": gem, "groq": groq})
    cid = new_chat(proj)
    events = go(cid, real_backends, cfg, text="faça as duas partes")
    kinds = [e["type"] for e in events]
    handoff_event = next(e for e in events if e["type"] == "handoff")
    assert handoff_event["via"] == "tools" and handoff_event["from"] == "gemini" and handoff_event["to"] == "groq"
    first = groq.calls[0]["messages"][-1]["content"]
    assert "gemini" in first and "criou parte1.txt" in first and first.endswith("faça as duas partes")
    assert kinds.index("fallback") < kinds.index("handoff") and events[-1]["backend"] == "groq"
    saved = chats.load(cid)
    assert saved["messages"][-1]["tools"] == ["criou parte1.txt (1 linhas)"]
    assert [e["type"] for e in saved["events"]] == ["fallback", "handoff"]
    # e a troca com contexto de hoje (CLI que entra depois) mostra o que foi feito ao lado da fala
    line = handoff._line(saved["messages"][-1])
    assert line.endswith("[ferramentas: criou parte1.txt (1 linhas)]")


def test_chain_stop_is_not_a_fallback_and_is_recorded_as_stopped(real_backends, cfg, proj, monkeypatch):
    def stop(model):
        agent_tools.cancel(cid)
        return turn(call("escrever_arquivo", "t1", caminho="nao.txt", conteudo="x"))
    routes_model(monkeypatch, {"gemini": ScriptedModel([stop]), "groq": ScriptedModel([final("não deveria")])})
    cid = new_chat(proj)
    events = go(cid, real_backends, cfg)
    assert events[-1]["type"] == "error" and "parado" in events[-1]["message"]
    assert "fallback" not in [e["type"] for e in events] and not (proj / "nao.txt").exists()
    assert agent_tools.cancel(cid) is False   # o registro foi limpo no fim do pedido


def test_chain_http_backend_without_agent_support_stays_plain(real_backends, cfg, proj, monkeypatch):
    """Um backend cujo `send` não aceita `agent` (como os de teste) só conversa: nada de TypeError."""
    class Plain(backends.Backend):
        def send(self, chat, text, system=None):
            yield {"type": "done", "text": "plain", "model": "m", "usage": None, "backend": self.id}
    table = {"gemini": Plain("gemini", {**cfg["backends"]["gemini"]})}
    cfg2 = {**cfg, "order": ["gemini"]}
    events = go(new_chat(proj, mode="read"), table, cfg2)
    assert events[-1]["text"] == "plain"
    edit = go(new_chat(proj, mode="edit"), table, cfg2)
    assert any(e["type"] == "notice" for e in edit) and edit[-1]["text"] == "plain"


def test_mode_ask_is_valid_everywhere_and_old_edit_chats_stay_edit():
    assert chats.MODES == ("read", "ask", "edit")
    cid = chats.new_chat("gemini", "m", mode="ask")["id"]
    assert chats.load(cid)["mode"] == "ask"
    chats.set_fields(cid, mode="edit")
    assert chats.load(cid)["mode"] == "edit"
    with pytest.raises(ValueError, match="'read', 'ask' ou 'edit'"):
        chats.set_fields(cid, mode="write")
    saved = chats.append_message(cid, "assistant", "x", backend="gemini", model="m", tools=["a", " ", "b" * 500])
    assert saved["messages"][-1]["tools"][0] == "a" and len(saved["messages"][-1]["tools"][1]) == chats.TOOL_NOTE_CHARS
    plain = chats.append_message(cid, "assistant", "y", backend="gemini", model="m", tools=[])
    assert "tools" not in plain["messages"][-1]


def test_agent_settings_fall_back_on_garbage():
    assert agent_tools.settings(None)["max_turns"] == 25
    assert agent_tools.settings({"agent": {"max_turns": 7}})["max_turns"] == 7
    for bad in (0, -1, True, "9", 10 ** 6, 2.5):
        assert agent_tools.settings({"agent": {"max_turns": bad}})["max_turns"] == 25
    assert agent_tools.settings({"agent": "x"})["command_timeout"] == 120


# ------------------------------------------------------------------ teto de tempo por mensagem (Épico 10, decisão 5.8)

def _deadline_session(proj, seconds, mode="read"):
    return make_session(proj, mode, config={"agent": {"max_message_seconds": seconds}})


def test_message_deadline_default_is_900_seconds_and_invalid_falls_back(proj):
    assert agent_tools.settings()["max_message_seconds"] == 900
    for bad in (0, -5, "10", True, 1.5, 10**9):
        assert agent_tools.settings({"agent": {"max_message_seconds": bad}})["max_message_seconds"] == 900
    assert agent_tools.settings({"agent": {"max_message_seconds": 60}})["max_message_seconds"] == 60


def test_deadline_stops_a_model_that_never_answers_and_says_what_was_done(proj, gemini_key, monkeypatch):
    (proj / "a.txt").write_text("oi", encoding="utf-8")
    backend = compat_backend()
    release = threading.Event()
    calls = []

    def hang(model):
        calls.append(1)
        release.wait(30)  # simula um provedor que não responde (o tempo da chamada é o do teto)
        return final("tarde demais")
    monkeypatch.setattr(backends.layer, "chat_route", ScriptedModel([turn(call("ler_arquivo", caminho="a.txt")), hang]))
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    started = time.monotonic()
    try:
        events = list(agent_tools.run_loop(backend, chat, "leia", None, _deadline_session(proj, 1)))
    finally:
        release.set()
    assert time.monotonic() - started < 6
    done = events[-1]
    assert done["type"] == "done" and done["text"].startswith("Parei: passou de 1 s nesta mensagem")
    assert "lendo" in done["text"] or "a.txt" in done["text"]
    assert events[-2]["type"] == "delta" and events[-2]["text"] == done["text"]
    assert done["tools"] and len(calls) == 1


def test_deadline_is_checked_between_steps_and_text_shows_minutes(proj, gemini_key, monkeypatch):
    (proj / "a.txt").write_text("oi", encoding="utf-8")
    backend = compat_backend()
    session = _deadline_session(proj, 120)
    model = ScriptedModel([turn(call("ler_arquivo", caminho="a.txt"), text="vou ler"),
                           lambda m: setattr(session, "deadline", time.monotonic() - 1) or
                           turn(call("ler_arquivo", "c2", caminho="a.txt")),
                           final("não devia chegar")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    events = list(agent_tools.run_loop(backend, chat, "leia", None, session))
    text = events[-1]["text"]
    assert text.startswith("Parei: passou de 2 min nesta mensagem") and "vou ler" in text
    assert len(model.calls) == 2 and len(session.steps) == 1  # o 2º passo nem começou


def test_model_call_never_gets_more_time_than_what_is_left(proj, gemini_key, monkeypatch):
    backend = compat_backend()
    model = ScriptedModel([final("ok")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    list(agent_tools.run_loop(backend, chat, "oi", None, _deadline_session(proj, 7)))
    assert 1 <= model.calls[0]["timeout"] <= 7


def test_deadline_caps_a_running_command(proj):
    session = _deadline_session(proj, 2, "edit")
    started = time.monotonic()
    out = run_tool(session, "executar_comando", comando="Start-Sleep -Seconds 30", tempo=60)
    assert time.monotonic() - started < 15 and "passou de 2s" in out.text


def test_stop_during_a_hanging_model_call_still_cancels(proj, gemini_key, monkeypatch):
    backend = compat_backend()
    release = threading.Event()
    monkeypatch.setattr(backends.layer, "chat_route", ScriptedModel([lambda m: release.wait(30) or final("x")]))
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    session = make_session(proj, "read")
    threading.Timer(0.5, session.cancel.set).start()
    try:
        with pytest.raises(agent_tools.Cancelled):
            list(agent_tools.run_loop(backend, chat, "oi", None, session))
    finally:
        release.set()


def test_second_backend_session_gets_only_what_is_left_of_the_message_clock(proj, gemini_key, monkeypatch):
    clock = agent_tools.MessageClock(30, time.monotonic() - 20)  # o 1º backend já gastou 20 s
    session = make_session(proj, "read", clock=clock)
    model = ScriptedModel([final("ok")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "read"}
    list(agent_tools.run_loop(compat_backend(), chat, "oi", None, session))
    assert 1 <= model.calls[0]["timeout"] <= 10
    spent = agent_tools.MessageClock(30, time.monotonic() - 40)
    session2 = make_session(proj, "read", clock=spent)
    model2 = ScriptedModel([final("não devia chamar")])
    monkeypatch.setattr(backends.layer, "chat_route", model2)
    events = list(agent_tools.run_loop(compat_backend(), chat, "oi", None, session2))
    assert model2.calls == [] and events[-1]["text"].startswith("Parei: passou de 30 s")


def test_waiting_for_the_owner_approval_does_not_count_against_the_deadline(proj, gemini_key, monkeypatch):
    def slow_owner(action, target, detail, diff):
        time.sleep(1.6)  # o dono pensando: mais que o teto de 1 s
        return "allow"
    session = make_session(proj, "ask", approve=slow_owner, config={"agent": {"max_message_seconds": 1}})
    model = ScriptedModel([turn(call("escrever_arquivo", caminho="n.txt", conteudo="x")),
                           final("pronto")])
    monkeypatch.setattr(backends.layer, "chat_route", model)
    chat = {"id": "c1", "messages": [], "project_dir": str(proj), "mode": "ask"}
    events = list(agent_tools.run_loop(compat_backend(), chat, "crie", None, session))
    assert (proj / "n.txt").exists()
    assert events[-1]["text"].startswith("pronto") and "Parei" not in events[-1]["text"]
