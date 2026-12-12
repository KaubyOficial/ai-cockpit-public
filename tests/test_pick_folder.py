"""Story 8.3 (servidor): POST /api/pick-folder com o diálogo simulado + travas + última pasta."""
import http.client
import json
import os
import sys
import threading

import pytest

from cockpit import chats, logsetup, pick_folder, server
from cockpit import config as cfgmod
from cockpit import setupcheck


@pytest.fixture(autouse=True)
def layer_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def live(tmp_path):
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


def call(httpd, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=15)
    try:
        data = b"" if body is None and method in ("POST", "PUT", "PATCH") else None
        send = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        if data is not None:
            send.setdefault("Content-Type", "application/json")
            send["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=send)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "meu projeto"
    folder.mkdir()
    return folder


def fake_dialog(monkeypatch, answer, seen=None):
    def run(initial=None, timeout=0):
        if seen is not None:
            seen.append(initial)
        return answer() if callable(answer) else answer
    monkeypatch.setattr(pick_folder, "run_dialog", run)


# ---------------------------------------------------------------- escolheu / cancelou

def test_chose_a_folder_returns_it_and_remembers_it(live, project, monkeypatch):
    fake_dialog(monkeypatch, str(project))
    status, body = call(live, "POST", "/api/pick-folder")
    assert status == 200 and body == {"path": str(project.resolve())}
    assert call(live, "GET", "/api/pick-folder/last") == (200, {"path": str(project.resolve())})
    assert (pick_folder.last_path()).is_file()


def test_cancelled_returns_null_and_keeps_the_previous_choice(live, project, monkeypatch):
    fake_dialog(monkeypatch, str(project))
    call(live, "POST", "/api/pick-folder")
    fake_dialog(monkeypatch, None)
    assert call(live, "POST", "/api/pick-folder") == (200, {"path": None})
    assert call(live, "GET", "/api/pick-folder/last")[1]["path"] == str(project.resolve())


def test_no_choice_yet_means_last_is_null(live):
    assert call(live, "GET", "/api/pick-folder/last") == (200, {"path": None})


def test_next_dialog_starts_in_the_last_chosen_folder(live, project, monkeypatch):
    seen = []
    fake_dialog(monkeypatch, str(project), seen)
    call(live, "POST", "/api/pick-folder")
    call(live, "POST", "/api/pick-folder")
    assert seen == [None, str(project.resolve())]


def test_last_folder_that_was_deleted_is_no_longer_offered(live, project, monkeypatch):
    fake_dialog(monkeypatch, str(project))
    call(live, "POST", "/api/pick-folder")
    project.rmdir()
    assert call(live, "GET", "/api/pick-folder/last") == (200, {"path": None})


# ---------------------------------------------------------------- ocupado

def test_second_dialog_while_one_is_open_is_refused_with_409(live, project, monkeypatch):
    opened, release = threading.Event(), threading.Event()

    def slow():
        opened.set()
        release.wait(15)
        return None

    fake_dialog(monkeypatch, slow)
    first = {}
    thread = threading.Thread(target=lambda: first.update(r=call(live, "POST", "/api/pick-folder")))
    thread.start()
    try:
        assert opened.wait(10)
        status, body = call(live, "POST", "/api/pick-folder")
        assert status == 409 and "diálogo de pasta aberto" in body["error"]
    finally:
        release.set()
        thread.join(10)
    assert first["r"] == (200, {"path": None})
    assert call(live, "POST", "/api/pick-folder")[0] == 200      # depois de fechar, libera


# ---------------------------------------------------------------- travas do files.py

def test_drive_root_is_refused_and_not_remembered(live, monkeypatch):
    fake_dialog(monkeypatch, os.path.abspath(os.sep))
    status, body = call(live, "POST", "/api/pick-folder")
    assert status == 400 and "raiz do disco" in body["error"] and "'root'" not in body["error"]
    assert call(live, "GET", "/api/pick-folder/last")[1]["path"] is None


def test_secrets_folder_and_inside_it_are_refused(live, home, monkeypatch):
    secrets = home / ".secrets"
    (secrets / "sub").mkdir(parents=True)
    for target in (secrets, secrets / "sub"):
        fake_dialog(monkeypatch, str(target))
        status, body = call(live, "POST", "/api/pick-folder")
        assert status == 400 and "chaves" in body["error"]
    assert call(live, "GET", "/api/pick-folder/last")[1]["path"] is None


@pytest.mark.skipif(sys.platform != "win32", reason="junção: Windows")
def test_junction_into_secrets_is_resolved_then_refused(live, home, tmp_path, monkeypatch):
    import subprocess
    secrets = home / ".secrets"
    secrets.mkdir()
    link = tmp_path / "atalho"
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(secrets)], capture_output=True)
    if done.returncode != 0:
        pytest.skip("sem permissão para criar junção")
    fake_dialog(monkeypatch, str(link))
    status, body = call(live, "POST", "/api/pick-folder")
    assert status == 400 and "chaves" in body["error"]


def test_a_path_that_does_not_exist_is_refused(live, tmp_path, monkeypatch):
    fake_dialog(monkeypatch, str(tmp_path / "nao-existe"))
    status, body = call(live, "POST", "/api/pick-folder")
    assert status == 400 and "não existe" in body["error"]


# ---------------------------------------------------------------- quem chama

def test_non_local_caller_is_refused(live, monkeypatch):
    fake_dialog(monkeypatch, pytest.fail)
    monkeypatch.setattr(server, "LOCAL_PEERS", ("192.0.2.9",))
    assert call(live, "POST", "/api/pick-folder")[0] == 403
    assert call(live, "GET", "/api/pick-folder/last")[0] == 403


def test_same_guards_as_the_other_post_endpoints(live, monkeypatch):
    fake_dialog(monkeypatch, pytest.fail)
    assert call(live, "POST", "/api/pick-folder", headers={"Origin": "http://evil.example"})[0] == 403
    assert call(live, "POST", "/api/pick-folder", headers={"Host": "evil.example"})[0] == 421
    status, _ = call(live, "POST", "/api/pick-folder", headers={"Content-Type": "text/plain",
                                                                 "Content-Length": "0"})
    assert status == 415
    assert call(live, "GET", "/api/pick-folder")[0] == 405


def test_dialog_failures_become_clear_errors(live, monkeypatch):
    def no_tk():
        raise pick_folder.PickError(501, pick_folder.MSG_NO_TK)
    fake_dialog(monkeypatch, no_tk)
    status, body = call(live, "POST", "/api/pick-folder")
    assert status == 501 and "tkinter" in body["error"]


# ---------------------------------------------------------------- o subprocesso do diálogo

def test_run_dialog_reads_the_path_the_subprocess_prints(monkeypatch):
    class Done:
        returncode = 0
        pid = 1

        def communicate(self, timeout=None):
            return json.dumps({"path": "C:/x/ç"}).encode("utf-8"), b""

    monkeypatch.setattr(pick_folder.subprocess, "Popen", lambda *a, **k: Done())
    assert pick_folder.run_dialog("C:/ini") == "C:/x/ç"


def test_run_dialog_exit_2_is_missing_tkinter_and_garbage_is_an_error(monkeypatch):
    class Done:
        pid = 1

        def __init__(self, code, out=b""):
            self.returncode, self.out = code, out

        def communicate(self, timeout=None):
            return self.out, b""

    monkeypatch.setattr(pick_folder.subprocess, "Popen", lambda *a, **k: Done(2))
    with pytest.raises(pick_folder.PickError) as err:
        pick_folder.run_dialog()
    assert err.value.status == 501
    monkeypatch.setattr(pick_folder.subprocess, "Popen", lambda *a, **k: Done(0, b"lixo"))
    with pytest.raises(pick_folder.PickError) as err:
        pick_folder.run_dialog()
    assert err.value.status == 500


def test_run_dialog_timeout_kills_only_its_own_pid(monkeypatch):
    killed = []

    class Slow:
        pid = 4321
        returncode = None
        calls = 0

        def communicate(self, timeout=None):
            Slow.calls += 1
            if Slow.calls == 1:
                raise pick_folder.subprocess.TimeoutExpired("x", timeout)
            return b"", b""

    monkeypatch.setattr(pick_folder.subprocess, "Popen", lambda *a, **k: Slow())
    monkeypatch.setattr(pick_folder.procs, "kill_tree", killed.append)
    with pytest.raises(pick_folder.PickError) as err:
        pick_folder.run_dialog(timeout=1)
    assert err.value.status == 504 and killed == [4321]


# ---------------------------------------------------------------- CLI sem pasta

def test_cli_chat_without_a_folder_is_refused_on_send_not_sent_to_a_random_folder(live):
    chat = chats.new_chat("claude_code", "sonnet")
    status, body = call(live, "POST", f"/api/chats/{chat['id']}/messages", {"text": "oi"})
    assert status == 409
    assert "precisa de uma pasta de projeto" in body["error"] and "claude_code" in body["error"]
    assert chats.load(chat["id"]).get("project_dir") is None      # nada foi escolhido por ele


# ---------------------------------------------------------------- doctor --setup

def test_tkinter_check_ok_and_missing_is_optional_with_action():
    assert setupcheck.check_tkinter(lambda: None).state == setupcheck.OK

    def broken():
        raise ImportError("sem _tkinter")

    missing = setupcheck.check_tkinter(broken)
    assert missing.state == setupcheck.OPTIONAL and "ImportError" in missing.detail
    assert "tcl/tk" in missing.action


def test_real_tkinter_probe_works_on_this_machine():
    setupcheck._probe_tkinter()


def test_dialog_subprocess_without_tkinter_exits_2(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", None)      # `import tkinter` levanta ImportError
    assert pick_folder._dialog_main(None) == 2
