"""Botão direito da árvore (Story 9.3): cada ação feita / recusada pela trava / conflito de nome / Lixeira simulada.
Nada abre janela de verdade (o lançador é trocado por um registro) e nada vai à Lixeira de verdade."""
import http.client
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote

import pytest

from cockpit import file_actions as fa
from cockpit import files, keys, logsetup, server

WEB = Path(__file__).resolve().parent.parent / "web"


@pytest.fixture
def proj(tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    return folder


@pytest.fixture
def spawned(monkeypatch):
    class Calls(list):
        urls = []

    calls = Calls()
    monkeypatch.setattr(fa, "_spawn", lambda args, cwd=None, new_console=False: calls.append((list(args), cwd, new_console)))
    calls.urls = []
    monkeypatch.setattr(fa, "_open_url", lambda url: calls.urls.append(url) or True)
    return calls


@pytest.fixture
def trash(monkeypatch):
    """Lixeira simulada: apaga de verdade só dentro da pasta de teste do pytest (tmp_path)."""
    seen = []

    def fake(path):
        seen.append(path)
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)

    monkeypatch.setattr(fa, "_trash", fake)
    return seen


def put(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return path


def refused(status, fn, *args, **kwargs):
    with pytest.raises(files.FileError) as info:
        fn(*args, **kwargs)
    assert info.value.status == status, info.value.message
    return info.value


# ---------------------------------------------------------------- nomes

@pytest.mark.parametrize("name", ["", " ", "a/b", "a\\b", "x.", "x ", " x", "CON", "nul.txt", "a:b", "a<b", "a|b", "a?b", "a*b",
                                  'a"b', "..", "a\nb", "n" * 256])
def test_invalid_names_are_refused(name):
    refused(400, fa.check_name, name)


@pytest.mark.parametrize("name", ["a.md", "relatório final.docx", ".env", "a (cópia).md", "ç-ã_1.py"])
def test_valid_names_pass(name):
    assert fa.check_name(name) == name


# ---------------------------------------------------------------- novo

def test_new_file_and_dir_are_created(proj):
    assert fa.new(str(proj), "a.md", "file") == {"path": "a.md", "kind": "file"}
    assert (proj / "a.md").read_bytes() == b""
    put(proj / "sub" / "x.txt")
    assert fa.new(str(proj), "sub/nova", "dir")["path"] == "sub/nova"
    assert (proj / "sub" / "nova").is_dir()


def test_new_refuses_existing_name_and_changes_nothing(proj):
    put(proj / "a.md", "conteúdo")
    err = refused(409, fa.new, str(proj), "A.MD", "file")  # o Windows não diferencia a caixa
    assert err.extra.get("conflict") is True
    assert (proj / "a.md").read_text(encoding="utf-8") == "conteúdo"


def test_new_refuses_bad_input(proj):
    refused(400, fa.new, str(proj), "", "file")
    refused(400, fa.new, str(proj), "a.md", "link")
    refused(400, fa.new, str(proj), "CON", "file")
    refused(400, fa.new, str(proj), "x.", "file")
    refused(400, fa.new, str(proj), "nao/existe/a.md", "file")
    refused(400, fa.new, str(proj), "../fora.md", "file")
    assert list(proj.iterdir()) == []


def test_new_is_locked_out_of_secrets(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".secrets").mkdir(parents=True)
    monkeypatch.setattr(files, "_secrets_dir", lambda: home / ".secrets")
    # a raiz dentro de .secrets nem é aceita
    refused(400, fa.new, str(home / ".secrets"), "a.md", "file")
    assert list((home / ".secrets").iterdir()) == []


# ---------------------------------------------------------------- renomear

def test_rename_file_and_dir(proj):
    put(proj / "a.md")
    put(proj / "d" / "f.txt")
    assert fa.rename(str(proj), "a.md", "b.md") == {"path": "b.md", "from": "a.md"}
    assert not (proj / "a.md").exists() and (proj / "b.md").exists()
    assert fa.rename(str(proj), "d", "dd")["path"] == "dd"
    assert (proj / "dd" / "f.txt").exists()


def test_rename_only_case_is_allowed(proj):
    put(proj / "a.md")
    assert fa.rename(str(proj), "a.md", "A.md")["path"] == "A.md"
    assert "A.md" in os.listdir(proj)


def test_rename_conflict_invalid_missing_root_and_same(proj):
    put(proj / "a.md", "A")
    put(proj / "b.md", "B")
    assert refused(409, fa.rename, str(proj), "a.md", "b.md").extra.get("conflict") is True
    assert (proj / "a.md").read_text() == "A" and (proj / "b.md").read_text() == "B"
    refused(400, fa.rename, str(proj), "a.md", "x/y.md")
    refused(400, fa.rename, str(proj), "a.md", "con")
    refused(400, fa.rename, str(proj), "a.md", "a.md")
    refused(404, fa.rename, str(proj), "nao.md", "z.md")
    refused(400, fa.rename, str(proj), "", "z.md")  # a pasta raiz não se renomeia


def test_rename_blocked_for_path_escaping_the_root(proj, tmp_path):
    put(tmp_path / "fora.md")
    refused(400, fa.rename, str(proj), "../fora.md", "z.md")
    assert (tmp_path / "fora.md").exists()


# ---------------------------------------------------------------- copiar / mover

def test_copy_file_and_dir_to_another_folder(proj):
    put(proj / "a.md", "A")
    put(proj / "d" / "f.txt", "F")
    (proj / "dest").mkdir()
    assert fa.copy(str(proj), "a.md", "dest")["path"] == "dest/a.md"
    assert fa.copy(str(proj), "d", "dest")["path"] == "dest/d"
    assert (proj / "dest" / "d" / "f.txt").read_text() == "F"
    assert (proj / "a.md").exists() and (proj / "d" / "f.txt").exists()


def test_copy_in_same_folder_makes_a_numbered_copy(proj):
    put(proj / "a.md", "A")
    assert fa.copy(str(proj), "a.md", "")["path"] == "a (cópia).md"
    assert fa.copy(str(proj), "a.md", "")["path"] == "a (cópia 2).md"
    assert (proj / "a (cópia 2).md").read_text() == "A"


def test_copy_conflict_elsewhere_and_bad_destination(proj):
    put(proj / "a.md", "A")
    put(proj / "dest" / "a.md", "OUTRO")
    assert refused(409, fa.copy, str(proj), "a.md", "dest").extra.get("conflict") is True
    assert (proj / "dest" / "a.md").read_text() == "OUTRO"
    refused(400, fa.copy, str(proj), "a.md", "a.md")  # destino é arquivo
    refused(400, fa.copy, str(proj), "a.md", "../")  # sai da pasta
    refused(404, fa.copy, str(proj), "nao.md", "dest")
    (proj / "d").mkdir()
    refused(400, fa.copy, str(proj), "d", "d")  # pasta dentro dela mesma


def test_move_file_and_dir(proj):
    put(proj / "a.md", "A")
    put(proj / "d" / "f.txt", "F")
    (proj / "dest").mkdir()
    assert fa.move(str(proj), "a.md", "dest") == {"path": "dest/a.md", "from": "a.md"}
    assert not (proj / "a.md").exists() and (proj / "dest" / "a.md").read_text() == "A"
    assert fa.move(str(proj), "d", "dest")["path"] == "dest/d"
    assert (proj / "dest" / "d" / "f.txt").exists()


def test_move_conflict_same_place_and_into_itself(proj):
    put(proj / "a.md", "A")
    put(proj / "dest" / "a.md", "OUTRO")
    assert refused(409, fa.move, str(proj), "a.md", "dest").extra.get("conflict") is True
    assert (proj / "a.md").read_text() == "A" and (proj / "dest" / "a.md").read_text() == "OUTRO"
    refused(400, fa.move, str(proj), "a.md", "")
    put(proj / "p" / "q" / "x.txt")
    refused(400, fa.move, str(proj), "p", "p/q")
    assert (proj / "p" / "q" / "x.txt").exists()


def test_copy_and_move_refuse_junctions(proj, tmp_path):
    real = tmp_path / "real"
    put(real / "z.txt")
    link = proj / "lnk"
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout
    (proj / "dest").mkdir()
    # um link para fora nem é alcançável (403 da trava); nada do alvo real é tocado
    for fn in (fa.move, fa.copy):
        with pytest.raises(files.FileError):
            fn(str(proj), "lnk", "dest")
    assert (real / "z.txt").exists()


# ---------------------------------------------------------------- Lixeira (simulada)

def test_delete_goes_through_the_recycle_bin_function(proj, trash):
    put(proj / "a.md")
    put(proj / "d" / "f.txt")
    assert fa.delete(str(proj), "a.md") == {"path": "a.md", "trashed": True}
    assert fa.delete(str(proj), "d")["trashed"] is True
    assert [os.path.basename(p) for p in trash] == ["a.md", "d"]
    assert not (proj / "a.md").exists() and not (proj / "d").exists()


def test_delete_refusals_never_reach_the_bin(proj, trash, tmp_path):
    put(tmp_path / "fora.md")
    refused(400, fa.delete, str(proj), "")  # raiz
    refused(404, fa.delete, str(proj), "nao.md")
    refused(400, fa.delete, str(proj), "../fora.md")
    assert trash == [] and (tmp_path / "fora.md").exists()


def test_delete_reports_failure_and_item_that_stays(proj, monkeypatch):
    put(proj / "a.md")

    def boom(path):
        raise OSError("sem Lixeira")

    monkeypatch.setattr(fa, "_trash", boom)
    refused(500, fa.delete, str(proj), "a.md")
    monkeypatch.setattr(fa, "_trash", lambda path: None)  # "funcionou", mas o item continua
    err = refused(500, fa.delete, str(proj), "a.md")
    assert "nada foi apagado" in err.message and (proj / "a.md").exists()


def test_real_trash_function_builds_a_correct_call(proj, monkeypatch):
    """A chamada ao Windows (sem executar): duplo nulo no fim, ALLOWUNDO ligado, NOCONFIRMATION desligado."""
    captured = {}

    class FakeShell:
        def SHFileOperationW(self, ref):  # noqa: N802
            op = ref._obj
            captured.update(func=op.wFunc, frm=op.pFrom, flags=op.fFlags)
            return 0

    class FakeWin:
        shell32 = FakeShell()

    monkeypatch.setattr(fa.ctypes, "windll", FakeWin(), raising=False)
    fa._trash(str(proj / "a.md"))
    assert captured["func"] == 3 and captured["frm"] == str(proj / "a.md")  # o ctypes lê só até o 1º nulo; o 2º nulo vem dele
    assert captured["flags"] & 0x0040 and not captured["flags"] & 0x0010


# ---------------------------------------------------------------- abrir fora (lançador trocado)

def test_reveal_selects_the_item_and_root_just_opens(proj, spawned):
    put(proj / "a b" / "c.md")
    fa.reveal(str(proj), "a b/c.md")
    args = spawned[-1][0]
    assert args[0] == "explorer.exe" and args[1] == "/select," + os.path.realpath(proj / "a b" / "c.md")
    fa.reveal(str(proj), "")
    assert spawned[-1][0] == ["explorer.exe", os.path.realpath(proj)]
    refused(404, fa.reveal, str(proj), "nao.md")
    refused(400, fa.reveal, str(proj), "../x")


def test_open_with_only_for_files_and_never_through_a_shell(proj, spawned):
    put(proj / "a&b.md")
    (proj / "d").mkdir()
    fa.open_with(str(proj), "a&b.md")
    args = spawned[-1][0]
    assert args[:2] == ["rundll32.exe", "shell32.dll,OpenAs_RunDLL"] and args[2].endswith("a&b.md")
    refused(400, fa.open_with, str(proj), "d")
    refused(404, fa.open_with, str(proj), "nao.md")


def test_open_browser_uses_a_file_url_and_only_files(proj, spawned):
    put(proj / "p g.html")
    (proj / "d").mkdir()
    fa.open_browser(str(proj), "p g.html")
    assert spawned.urls[-1].startswith("file:///") and spawned.urls[-1].endswith("p%20g.html")
    refused(400, fa.open_browser, str(proj), "d")


def test_open_browser_without_a_browser_is_an_error(proj, monkeypatch):
    put(proj / "a.html")
    monkeypatch.setattr(fa, "_open_url", lambda url: False)
    refused(500, fa.open_browser, str(proj), "a.html")


def test_terminal_uses_wt_in_the_folder_of_the_file(proj, spawned, monkeypatch):
    put(proj / "d" / "a.md")
    monkeypatch.setattr(fa.shutil, "which", lambda name: "C:/x/wt.exe" if name == "wt" else None)
    out = fa.terminal(str(proj), "d/a.md")
    assert out["terminal"] == "wt" and spawned[-1][0] == ["C:/x/wt.exe", "-d", os.path.realpath(proj / "d")]
    fa.terminal(str(proj), "d")
    assert spawned[-1][0][-1] == os.path.realpath(proj / "d")
    fa.terminal(str(proj), "")
    assert spawned[-1][0][-1] == os.path.realpath(proj)


def test_terminal_falls_back_to_powershell_with_cwd_not_a_command_string(proj, spawned, monkeypatch):
    (proj / "o'brien").mkdir()
    monkeypatch.setattr(fa.shutil, "which", lambda name: None)
    out = fa.terminal(str(proj), "o'brien")
    args, cwd, console = spawned[-1]
    assert out["terminal"] == "powershell" and args == ["powershell.exe", "-NoExit"] and console is True
    assert cwd == os.path.realpath(proj / "o'brien")


def test_launch_failure_is_a_clear_error(proj, monkeypatch):
    put(proj / "a.md")

    def boom(*a, **k):
        raise OSError("não achou")

    monkeypatch.setattr(fa, "_spawn", boom)
    refused(500, fa.reveal, str(proj), "a.md")


# ---------------------------------------------------------------- referências

def test_refs_for_a_file_lists_the_files_that_mention_its_name(proj):
    put(proj / "lib" / "util.py", "def x(): pass\n")
    put(proj / "main.py", "import os\nfrom lib import util.py  # usa UTIL.PY\n")
    put(proj / "docs" / "n.md", "veja util.py aqui\n")
    put(proj / "other.txt", "nada\n")
    put(proj / "bin.dat", "util.py".encode() + b"\0\1\2")
    put(proj / "node_modules" / "m.js", "util.py")
    put(proj / ".git" / "c", "util.py")
    out = fa.refs(str(proj), "lib/util.py")
    assert out["query"] == "util.py" and out["truncated"] is False
    assert [r["path"] for r in out["results"]] == ["main.py", "docs/n.md"]  # arquivos da pasta primeiro, depois as subpastas
    assert out["results"][0]["line"] == 2 and "UTIL.PY" in out["results"][0]["text"]


def test_refs_masks_known_keys_in_snippets(proj, monkeypatch):
    monkeypatch.setattr(keys, "_known", {"A" * 40})
    put(proj / "t.py", "x\n")
    put(proj / "c.py", "t.py = 'sk-ant-api03-" + "A" * 40 + "'\n")
    out = fa.refs(str(proj), "t.py")
    assert out["results"] and "A" * 40 not in out["results"][0]["text"]


def test_find_in_folder_needs_a_query_and_stays_inside(proj):
    put(proj / "a" / "x.txt", "alvo aqui\n")
    put(proj / "b" / "y.txt", "alvo lá\n")
    refused(400, fa.refs, str(proj), "a", None)
    out = fa.refs(str(proj), "a", "alvo")
    assert [r["path"] for r in out["results"]] == ["a/x.txt"] and out["scope"] == "a"
    refused(400, fa.refs, str(proj), "../", "alvo")
    refused(404, fa.refs, str(proj), "nao", "alvo")


# ---------------------------------------------------------------- histórico (git de verdade num repositório de teste)

def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True, stdin=subprocess.DEVNULL)


@pytest.mark.skipif(shutil.which("git") is None, reason="git não está no PATH")
def test_history_and_at_with_a_real_repo(proj):
    git(proj, "init", "-q")
    put(proj / "a.md", "v1\n")
    git(proj, "add", ".")
    git(proj, "commit", "-q", "-m", "primeiro")
    put(proj / "a.md", "v2\n")
    git(proj, "commit", "-q", "-am", "segundo")
    out = fa.history(str(proj), "a.md")
    assert out["git"] is True and [c["subject"] for c in out["commits"]] == ["segundo", "primeiro"]
    old = out["commits"][1]
    assert fa.at(str(proj), "a.md", old["rev"])["content"] == "v1\n"
    assert fa.at(str(proj), "a.md", old["short"])["content"] == "v1\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git não está no PATH")
def test_history_in_a_subfolder_root_and_untracked_file(proj):
    git(proj, "init", "-q")
    put(proj / "sub" / "b.md", "b\n")
    git(proj, "add", ".")
    git(proj, "commit", "-q", "-m", "c1")
    assert [c["subject"] for c in fa.history(str(proj / "sub"), "b.md")["commits"]] == ["c1"]
    put(proj / "novo.md")
    out = fa.history(str(proj), "novo.md")
    assert out["git"] is True and out["commits"] == [] and out["message"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git não está no PATH")
def test_history_outside_a_git_repo_says_so(tmp_path, monkeypatch):
    # GIT_CEILING_DIRECTORIES garante que um repositório acima do tmp_path não conta
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    folder = tmp_path / "semgit"
    folder.mkdir()
    put(folder / "a.md")
    out = fa.history(str(folder), "a.md")
    assert out == {"git": False, "message": "sem histórico (não é repositório git)", "commits": []}


def test_at_refuses_bad_revisions_without_running_git(proj, monkeypatch):
    put(proj / "a.md")
    monkeypatch.setattr(fa, "_git", lambda *a, **k: pytest.fail("não devia chamar o git"))
    for rev in (None, "", "HEAD", "abc", "--help", "zzzzzzz", "a" * 41, "abcdef0; rm -rf /"):
        refused(400, fa.at, str(proj), "a.md", rev)
    refused(400, fa.at, str(proj), "", "abcdef0")
    refused(400, fa.at, str(proj), "../x", "abcdef0")


def test_at_refuses_binary_big_and_masks_keys(proj, monkeypatch):
    put(proj / "a.md")
    monkeypatch.setattr(fa, "_git", lambda *a, **k: (0, b"abc\0def", ""))
    refused(400, fa.at, str(proj), "a.md", "abcdef0")
    monkeypatch.setattr(fa, "_git", lambda *a, **k: (0, b"x" * (files.MAX_TEXT_BYTES + 1), ""))
    refused(413, fa.at, str(proj), "a.md", "abcdef0")
    monkeypatch.setattr(keys, "_known", {"B" * 40})
    monkeypatch.setattr(fa, "_git", lambda *a, **k: (0, ("k = sk-ant-api03-" + "B" * 40).encode(), ""))
    assert "B" * 40 not in fa.at(str(proj), "a.md", "abcdef0")["content"]
    monkeypatch.setattr(fa, "_git", lambda *a, **k: (128, b"", "fatal"))
    refused(404, fa.at, str(proj), "a.md", "abcdef0")


# ---------------------------------------------------------------- HTTP (rotas registradas, travas, só local)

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


def test_http_routes_do_the_actions_and_report_errors(live, proj, trash, spawned):
    root = str(proj)
    assert call(live, "POST", "/api/files/new", {"root": root, "rel": "a.md", "kind": "file"})[0] == 200
    status, body = call(live, "POST", "/api/files/new", {"root": root, "rel": "a.md", "kind": "file"})
    assert status == 409 and body["conflict"] is True and "já existe" in body["error"]
    assert call(live, "POST", "/api/files/rename", {"root": root, "rel": "a.md", "to": "b.md"})[1]["path"] == "b.md"
    assert call(live, "POST", "/api/files/new", {"root": root, "rel": "d", "kind": "dir"})[0] == 200
    assert call(live, "POST", "/api/files/copy", {"root": root, "rel": "b.md", "to": "d"})[1]["path"] == "d/b.md"
    assert call(live, "POST", "/api/files/move", {"root": root, "rel": "d/b.md", "to": ""})[0] == 409
    assert call(live, "POST", "/api/files/delete", {"root": root, "rel": "d"})[1]["trashed"] is True
    assert call(live, "POST", "/api/files/reveal", {"root": root, "rel": "b.md"})[0] == 200
    assert call(live, "POST", "/api/files/open-with", {"root": root, "rel": "b.md"})[0] == 200
    assert call(live, "POST", "/api/files/open-browser", {"root": root, "rel": "b.md"})[0] == 200
    assert call(live, "POST", "/api/files/terminal", {"root": root, "rel": ""})[0] == 200
    assert len(spawned) == 3 and len(spawned.urls) == 1
    status, body = call(live, "GET", "/api/files/refs?root=" + quote(root) + "&rel=b.md")
    assert status == 200 and body["results"] == []
    assert call(live, "GET", "/api/files/history?root=" + quote(root) + "&rel=b.md")[0] == 200
    assert call(live, "GET", "/api/files/at?root=" + quote(root) + "&rel=b.md&rev=HEAD")[0] == 400


def test_http_locks_and_unknown_actions(live, proj, trash):
    root = str(proj)
    assert call(live, "POST", "/api/files/delete", {"root": root, "rel": "../x"})[0] == 400
    assert call(live, "POST", "/api/files/delete", {"root": root, "rel": ""})[0] == 400
    assert call(live, "POST", "/api/files/new", {"rel": "a.md"})[0] == 400  # sem root
    assert call(live, "POST", "/api/files/nope", {"root": root})[0] == 404
    assert call(live, "GET", "/api/files/new")[0] == 405
    assert call(live, "POST", "/api/files/refs", {"root": root})[0] == 405
    assert trash == []


def test_launcher_routes_refuse_non_local_peers(proj, monkeypatch):
    """_check_local_peer: lançador (explorer/terminal/…) só para quem está nesta máquina."""
    src = Path(server.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _file_action("):src.index("def _file_query(")]
    assert "file_actions.LAUNCHERS" in body and "self._check_local_peer()" in body
    assert fa.LAUNCHERS == {"reveal", "open-with", "open-browser", "terminal"}
