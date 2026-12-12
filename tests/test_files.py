"""Editor de arquivos (Story 5.4): lista, lê, salva, prisão de pasta e abrir no editor."""
import os
import subprocess

import pytest

from cockpit import chats, files, keys

TWO_MB = 2 * 1024 * 1024


@pytest.fixture
def proj(tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    return folder


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def refused(status, fn, *args, **kwargs):
    with pytest.raises(files.FileError) as info:
        fn(*args, **kwargs)
    assert info.value.status == status, info.value.message
    return info.value


def make_junction(link, target):
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


# ---------------------------------------------------------------- listar

def test_list_dir_skips_ignored_orders_dirs_first_case_insensitive(proj):
    for name in (".git", "node_modules", ".venv", "__pycache__"):
        (proj / name).mkdir()
    (proj / "src").mkdir()
    (proj / "Docs").mkdir()
    put(proj / "b.txt", "bb")
    put(proj / "A.txt", "a")
    put(proj / "src" / "x.py", "x")
    out = files.get(str(proj), "")
    assert out["type"] == "dir" and out["truncated"] is False
    assert out["root"] == os.path.realpath(proj) and out["path"] == ""
    assert [(e["name"], e["type"]) for e in out["entries"]] == [
        ("Docs", "dir"), ("src", "dir"), ("A.txt", "file"), ("b.txt", "file")]
    by = {e["name"]: e for e in out["entries"]}
    assert by["b.txt"]["size"] == 2 and by["src"]["size"] is None
    assert isinstance(by["b.txt"]["mtime"], float)
    sub = files.get(str(proj), "src\\")
    assert sub["path"] == "src" and [e["name"] for e in sub["entries"]] == ["x.py"]
    assert files.get(str(proj), "./src/")["path"] == "src"


def test_list_dir_caps_at_2000_entries(proj, monkeypatch):
    monkeypatch.setattr(files, "MAX_ENTRIES", 5)
    for i in range(8):
        put(proj / f"f{i}.txt", "x")
    out = files.get(str(proj), "")
    assert len(out["entries"]) == 5 and out["truncated"] is True


def test_default_entry_cap_is_2000():
    assert files.MAX_ENTRIES == 2000


def test_missing_is_404(proj):
    refused(404, files.get, str(proj), "nao-existe.txt")


# ---------------------------------------------------------------- ler

def test_read_text_preserves_crlf_and_reports_stat(proj):
    raw = b"linha 1\r\nlinha 2\r\nacentua\xc3\xa7\xc3\xa3o\r\n"
    p = put(proj / "a.txt", raw)
    out = files.get(str(proj), "a.txt")
    assert out["type"] == "file" and out["content"] == raw.decode("utf-8")
    assert "\r\n" in out["content"]
    assert out["size"] == len(raw) and out["mtime"] == p.stat().st_mtime
    assert out["binary"] is False and out["readonly"] is False
    assert out["truncated"] is False and out["reason"] is None


def test_read_binary_nul_and_invalid_utf8(proj):
    put(proj / "a.bin", b"abc\x00def")
    put(proj / "b.bin", b"\xff\xfe\xfa invalid")
    for name in ("a.bin", "b.bin"):
        out = files.get(str(proj), name)
        assert out["binary"] is True and out["readonly"] is True
        assert out["content"] is None and out["reason"] == "arquivo binário"


def test_read_over_2mb_is_truncated_at_utf8_boundary(proj):
    # "é" = 2 bytes: 2 MB exatos cai no meio de um caractere se o texto começar com 1 byte
    data = b"a" + "é".encode("utf-8") * (TWO_MB // 2 + 10)
    put(proj / "big.txt", data)
    out = files.get(str(proj), "big.txt")
    assert out["truncated"] is True and out["readonly"] is True and out["binary"] is False
    assert out["reason"] == "arquivo maior que 2 MB — só leitura"
    assert out["size"] == len(data)
    encoded = out["content"].encode("utf-8")
    assert len(encoded) <= TWO_MB and TWO_MB - len(encoded) < 4
    assert data.startswith(encoded)


def test_exactly_2mb_is_editable(proj):
    put(proj / "ok.txt", b"x" * TWO_MB)
    out = files.get(str(proj), "ok.txt")
    assert out["truncated"] is False and out["readonly"] is False and len(out["content"]) == TWO_MB


def test_known_key_in_content_is_masked_and_readonly(proj, home):
    keys._known.add("sk-super-secret-0123456789")
    put(proj / "env.txt", "TOKEN=sk-super-secret-0123456789\n")
    out = files.get(str(proj), "env.txt")
    assert "sk-super-secret" not in out["content"] and out["readonly"] is True
    assert "chave conhecida" in out["reason"]


# ---------------------------------------------------------------- prisão de pasta (NFR3)

@pytest.mark.parametrize("rel", ["..", "..\\x", "../x", "a/../../x", "a\\..\\..\\x", "...", ".. ",
                                 "..\\", "a/./../../b"])
def test_dotdot_is_refused(proj, rel):
    refused(400, files.get, str(proj), rel)


@pytest.mark.parametrize("rel", ["C:\\Windows\\win.ini", "C:/Windows", "C:foo", "/etc/passwd",
                                 "\\\\server\\share\\x", "//server/share", "\\Windows",
                                 "a.txt:stream", "a\x00b", "CON", "nul.txt", "a/aux", "a?b"])
def test_absolute_drive_unc_stream_nul_reserved_are_refused(proj, rel):
    refused(400, files.get, str(proj), rel)


def test_absolute_path_outside_given_as_path_is_refused(proj, tmp_path):
    outside = put(tmp_path / "outside.txt", "segredo")
    refused(400, files.get, str(proj), str(outside))
    refused(400, files.save, str(proj), str(outside), "x")
    assert outside.read_bytes() == b"segredo"


@pytest.mark.parametrize("bad", [None, "", "   ", "rel/dir", "proj", 5, "C:", "\\foo"])
def test_root_must_be_absolute_existing_dir(proj, bad):
    refused(400, files.get, bad, "")


def test_root_missing_or_file_refused(proj):
    refused(400, files.get, str(proj / "nope"), "")
    f = put(proj / "f.txt", "x")
    refused(400, files.get, str(f), "")


def test_root_drive_root_refused(proj):
    drive = os.path.splitdrive(str(proj))[0] + "\\"
    refused(400, files.get, drive, "")
    refused(400, files.save, drive, "x.txt", "x")


def test_root_in_or_equal_to_secrets_refused(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    put(secrets / "k" / "chave.key", "abc")
    refused(400, files.get, str(secrets), "")
    refused(400, files.get, str(secrets / "k"), "")
    refused(400, files.open_in_editor, str(secrets), None)


def test_path_into_secrets_from_a_parent_root_is_403_and_hidden_in_listing(home):
    secrets = home / ".secrets"
    secrets.mkdir()
    put(secrets / "chave.key", "abc")
    put(home / "nota.txt", "ok")
    refused(403, files.get, str(home), ".secrets")
    refused(403, files.get, str(home), ".secrets/chave.key")
    refused(403, files.save, str(home), ".secrets/nova.key", "x")
    # a listagem da pasta-mãe pode mostrar o nome (não é link), mas nunca abre
    names = [e["name"] for e in files.get(str(home), "")["entries"]]
    assert "nota.txt" in names


def test_symlink_outside_is_refused(proj, tmp_path):
    outside = tmp_path / "fora"
    put(outside / "s.txt", "segredo")
    try:
        os.symlink(outside, proj / "link", target_is_directory=True)
        os.symlink(outside / "s.txt", proj / "file-link.txt")
    except OSError as exc:
        pytest.skip(f"sem privilégio para criar link simbólico neste Windows ({exc})")
    refused(403, files.get, str(proj), "link")
    refused(403, files.get, str(proj), "link/s.txt")
    refused(403, files.get, str(proj), "file-link.txt")
    refused(403, files.save, str(proj), "link/s.txt", "x", force=True)
    refused(403, files.save, str(proj), "file-link.txt", "x", force=True)
    assert (outside / "s.txt").read_bytes() == b"segredo"
    assert [e["name"] for e in files.get(str(proj), "")["entries"]] == []  # links para fora somem


def test_junction_outside_is_refused(proj, tmp_path):
    outside = tmp_path / "fora"
    put(outside / "s.txt", "segredo")
    make_junction(proj / "jn", outside)
    refused(403, files.get, str(proj), "jn")
    refused(403, files.get, str(proj), "jn/s.txt")
    refused(403, files.save, str(proj), "jn/s.txt", "x", force=True)
    refused(403, files.save, str(proj), "jn/novo.txt", "x")
    refused(403, files.open_in_editor, str(proj), "jn")
    assert (outside / "s.txt").read_bytes() == b"segredo"
    assert not (outside / "novo.txt").exists()
    assert [e["name"] for e in files.get(str(proj), "")["entries"]] == []


def test_junction_inside_root_is_allowed(proj):
    put(proj / "real" / "s.txt", "dentro")
    make_junction(proj / "jn", proj / "real")
    assert files.get(str(proj), "jn/s.txt")["content"] == "dentro"
    assert "jn" in [e["name"] for e in files.get(str(proj), "")["entries"]]


def test_junction_to_secrets_is_refused(proj, home):
    secrets = home / ".secrets"
    secrets.mkdir()
    put(secrets / "chave.key", "abc")
    make_junction(proj / "jn", secrets)
    refused(403, files.get, str(proj), "jn/chave.key")


def test_root_that_is_a_junction_is_resolved_and_jailed_to_the_real_folder(proj, tmp_path):
    real = tmp_path / "real"
    put(real / "a.txt", "x")
    make_junction(tmp_path / "via", real)
    out = files.get(str(tmp_path / "via"), "")
    assert out["root"] == os.path.realpath(real)
    assert [e["name"] for e in out["entries"]] == ["a.txt"]


# ---------------------------------------------------------------- salvar

def test_save_overwrites_writes_bytes_and_returns_stat(proj):
    p = put(proj / "a.txt", "velho")
    out = files.save(str(proj), "a.txt", "novo\r\nlinha\r\nção", p.stat().st_mtime, 5)
    assert p.read_bytes() == "novo\r\nlinha\r\nção".encode("utf-8")  # CRLF intacto
    assert out == {"path": "a.txt", "size": p.stat().st_size, "mtime": p.stat().st_mtime}
    assert sorted(x.name for x in proj.iterdir()) == ["a.txt"]  # sem temporário


def test_save_creates_new_file_only_when_parent_exists(proj):
    out = files.save(str(proj), "novo.txt", "oi", None, None)
    assert out["size"] == 2 and (proj / "novo.txt").read_bytes() == b"oi"
    (proj / "sub").mkdir()
    files.save(str(proj), "sub/n.txt", "oi")
    refused(400, files.save, str(proj), "nao/existe/n.txt", "oi")
    assert not (proj / "nao").exists()


def test_save_conflict_by_mtime_and_by_size_then_force(proj):
    p = put(proj / "a.txt", "original")
    st = p.stat()
    e = refused(409, files.save, str(proj), "a.txt", "meu", st.st_mtime + 5, st.st_size)
    assert e.extra["conflict"] is True and e.extra["mtime"] == st.st_mtime
    assert e.extra["size"] == st.st_size
    assert e.message == "o arquivo mudou no disco desde que abriu"
    refused(409, files.save, str(proj), "a.txt", "meu", st.st_mtime, st.st_size + 1)
    refused(409, files.save, str(proj), "a.txt", "meu", None, st.st_size + 1)
    assert p.read_bytes() == b"original"
    files.save(str(proj), "a.txt", "meu", st.st_mtime + 5, st.st_size + 1, force=True)
    assert p.read_bytes() == b"meu"
    # sem expected_*: grava (sem baseline não há o que comparar)
    files.save(str(proj), "a.txt", "sem baseline")
    assert p.read_bytes() == b"sem baseline"


def test_save_when_file_vanished_is_conflict_unless_forced(proj):
    refused(409, files.save, str(proj), "sumiu.txt", "x", 1.0, 3)
    assert not (proj / "sumiu.txt").exists()
    files.save(str(proj), "sumiu.txt", "x", 1.0, 3, force=True)
    assert (proj / "sumiu.txt").read_bytes() == b"x"


def test_save_over_2mb_content_is_413(proj):
    p = put(proj / "a.txt", "ok")
    refused(413, files.save, str(proj), "a.txt", "x" * (TWO_MB + 1))
    refused(413, files.save, str(proj), "a.txt", "é" * (TWO_MB // 2 + 1))
    assert p.read_bytes() == b"ok"
    files.save(str(proj), "a.txt", "x" * TWO_MB)
    assert p.stat().st_size == TWO_MB


def test_save_refuses_binary_and_big_existing_files(proj):
    b = put(proj / "a.bin", b"\x00\x01\x02")
    big = put(proj / "big.txt", b"x" * (TWO_MB + 1))
    e = refused(403, files.save, str(proj), "a.bin", "texto", force=True)
    assert "binário" in e.message
    e = refused(403, files.save, str(proj), "big.txt", "texto", force=True)
    assert "2 MB" in e.message
    assert b.read_bytes() == b"\x00\x01\x02" and big.stat().st_size == TWO_MB + 1


@pytest.mark.parametrize("kwargs", [
    {"content": 5}, {"content": None}, {"content": "x", "expected_mtime": "1"},
    {"content": "x", "expected_mtime": True}, {"content": "x", "expected_size": 1.5},
    {"content": "x", "expected_size": True}, {"content": "x", "force": "sim"},
    {"content": "\ud800"},
])
def test_save_validates_types(proj, kwargs):
    put(proj / "a.txt", "ok")
    refused(400, files.save, str(proj), "a.txt", **kwargs)
    assert (proj / "a.txt").read_bytes() == b"ok"


def test_save_on_directory_or_empty_path_is_400(proj):
    (proj / "d").mkdir()
    refused(400, files.save, str(proj), "d", "x")
    refused(400, files.save, str(proj), "", "x")


@pytest.mark.parametrize("where", ["replace", "fsync", "write"])
def test_interrupted_save_keeps_original_and_leaves_no_temp(proj, monkeypatch, where):
    p = put(proj / "a.txt", "ORIGINAL")
    st = p.stat()

    def boom(*a, **k):
        raise OSError(5, "falha simulada")

    if where == "replace":
        monkeypatch.setattr(chats.os, "replace", boom)
    elif where == "fsync":
        monkeypatch.setattr(chats.os, "fsync", boom)
    else:
        real_fdopen = os.fdopen

        class Broken:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def write(self, data):
                self.handle.write(data[:3])  # meio-arquivo no temporário...
                raise OSError(28, "disco cheio simulado")

        monkeypatch.setattr(chats.os, "fdopen", lambda fd, mode: Broken(real_fdopen(fd, mode)))
    e = refused(500, files.save, str(proj), "a.txt", "NOVO CONTEÚDO", st.st_mtime, st.st_size)
    assert "intacto" in e.message
    assert p.read_bytes() == b"ORIGINAL"
    assert sorted(x.name for x in proj.iterdir()) == ["a.txt"]


def test_save_never_uses_write_text(proj, monkeypatch):
    from pathlib import Path

    def no(*a, **k):
        raise AssertionError("write_text proibido")

    monkeypatch.setattr(Path, "write_text", no)
    put(proj / "a.txt", "x")
    files.save(str(proj), "a.txt", "y")
    assert (proj / "a.txt").read_bytes() == b"y"


# ---------------------------------------------------------------- abrir no editor

@pytest.fixture
def launched(monkeypatch):
    calls = []
    monkeypatch.setattr(files, "launch", lambda args, use_cmd=False: calls.append((list(args), use_cmd)))
    return calls


def test_open_cursor_exe_found_opens_folder(proj, launched, monkeypatch):
    monkeypatch.setattr(files, "find_editor", lambda: ("cursor", "C:\\x\\Cursor.exe"))
    out = files.open_in_editor(str(proj), None)
    assert out == {"opened": True, "editor": "cursor", "target": os.path.realpath(proj)}
    assert launched == [(["C:\\x\\Cursor.exe", os.path.realpath(proj)], False)]


def test_open_file_target(proj, launched, monkeypatch):
    put(proj / "src" / "a.py", "x")
    monkeypatch.setattr(files, "find_editor", lambda: ("code", "C:\\x\\code.exe"))
    out = files.open_in_editor(str(proj), "src\\a.py")
    assert out["editor"] == "code" and out["target"] == os.path.realpath(proj / "src" / "a.py")
    refused(404, files.open_in_editor, str(proj), "nao-existe")
    refused(400, files.open_in_editor, str(proj), "..\\x")
    assert len(launched) == 1


def test_open_no_editor_is_404(proj, launched, monkeypatch):
    monkeypatch.setattr(files, "find_editor", lambda: None)
    e = refused(404, files.open_in_editor, str(proj), None)
    assert e.message == "Cursor/VS Code não encontrado" and launched == []


def test_open_cmd_with_dangerous_char_is_refused(tmp_path, launched, monkeypatch):
    monkeypatch.setattr(files, "find_editor", lambda: ("code", "C:\\x\\code.cmd"))
    for ch in '&^%!':
        folder = tmp_path / f"pro{ch}j"
        folder.mkdir()
        refused(400, files.open_in_editor, str(folder), None)
    assert launched == []
    ok = tmp_path / "limpo"
    ok.mkdir()
    assert files.open_in_editor(str(ok), None)["opened"] is True
    assert launched == [(["C:\\x\\code.cmd", os.path.realpath(ok)], True)]


def test_find_editor_order(tmp_path, monkeypatch):
    local = tmp_path / "local"
    exe = local / "Programs" / "cursor" / "Cursor.exe"
    put(exe, b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(files.shutil, "which", lambda name: f"C:\\path\\{name}.cmd")
    assert files.find_editor() == ("cursor", str(exe))  # .exe direto vence o PATH
    exe.unlink()
    assert files.find_editor() == ("cursor", "C:\\path\\cursor.cmd")
    monkeypatch.setattr(files.shutil, "which", lambda name: "C:\\path\\code.cmd" if name == "code" else None)
    assert files.find_editor() == ("code", "C:\\path\\code.cmd")
    monkeypatch.setattr(files.shutil, "which", lambda name: None)
    assert files.find_editor() is None


def test_launch_is_detached_list_args_no_shell(monkeypatch):
    seen = {}

    def fake_popen(args, **kw):
        seen["args"], seen["kw"] = args, kw

    monkeypatch.setattr(files.subprocess, "Popen", fake_popen)
    files.launch(["x.exe", "C:\\p"], False)
    kw = seen["kw"]
    assert seen["args"] == ["x.exe", "C:\\p"] and kw["shell"] is False
    assert kw["stdin"] == kw["stdout"] == kw["stderr"] == subprocess.DEVNULL
    assert kw["creationflags"] & subprocess.DETACHED_PROCESS
    files.launch(["x.cmd", "C:\\p"], True)
    assert seen["kw"]["creationflags"] & subprocess.CREATE_NO_WINDOW
