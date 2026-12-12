"""Story 8.5: janela própria (Edge --app). Unit com fakes + prova real no Windows."""
import io
import sys

import pytest

from cockpit import __main__ as cli
from cockpit import dialogs, janela, launcher

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="janela do Edge: Windows")
URL = "http://127.0.0.1:5297"


class Fakes:
    def __init__(self, existing=None, shown_after=0):
        self.existing = existing
        self.shown_after = shown_after
        self.finds = 0
        self.focused = []
        self.spawned = []
        self.browser = []
        self.iconed = []

    def finder(self):
        self.finds += 1
        if self.existing:
            return self.existing
        if self.spawned and self.finds > self.shown_after:
            return 777
        return None

    def focuser(self, hwnd):
        self.focused.append(hwnd)

    def spawner(self, argv):
        self.spawned.append(argv)

    def applier(self, hwnd):
        self.iconed.append(hwnd)


def run(fakes, **kwargs):
    out = io.StringIO()
    kwargs.setdefault("edge", "C:/Edge/msedge.exe")
    kwargs.setdefault("timeout", 3)
    result = janela.open_app(URL, out=out, finder=fakes.finder, focuser=fakes.focuser,
                             spawner=fakes.spawner, browser=fakes.browser.append,
                             icon_applier=fakes.applier, **kwargs)
    return result, out.getvalue()


def test_app_argv_has_app_profile_and_maximized(tmp_path):
    argv = janela.app_argv("C:/Edge/msedge.exe", URL, tmp_path / "janela")
    assert argv[0] == "C:/Edge/msedge.exe"
    assert f"--app={URL}" in argv and f"--user-data-dir={tmp_path / 'janela'}" in argv
    assert "--start-maximized" in argv


def test_profile_lives_in_data_janela_outside_git():
    assert janela.profile_dir().name == "janela" and janela.profile_dir().parent.name == "data"
    ignore = (janela.paths.project_root() / ".gitignore").read_bytes().decode("utf-8").splitlines()
    assert "data/" in ignore


def test_opens_a_new_window_when_none_exists_and_focuses_it():
    fakes = Fakes()
    result, _ = run(fakes)
    assert result == "aberta"
    assert len(fakes.spawned) == 1 and f"--app={URL}" in fakes.spawned[0]
    assert fakes.focused == [777] and fakes.browser == []
    assert fakes.iconed == [777]                                  # o ícone vai na janela recém-aberta


def test_second_open_only_brings_the_window_to_the_front():
    fakes = Fakes(existing=4242)
    result, out = run(fakes)
    assert result == "focada" and fakes.spawned == [] and fakes.focused == [4242]
    assert fakes.iconed == [4242]                                 # ...e de novo ao trazer a que já existe
    assert "já aberta" in out


def test_without_edge_falls_back_to_the_default_browser_and_warns(monkeypatch):
    monkeypatch.setattr(janela, "find_edge", lambda: None)
    boxes = []
    monkeypatch.setattr(dialogs, "message_box", lambda title, text, kind="error": boxes.append((text, kind)))
    fakes = Fakes()
    out = io.StringIO()
    result = janela.open_app(URL, hidden=True, out=out, finder=fakes.finder, focuser=fakes.focuser,
                             spawner=fakes.spawner, browser=fakes.browser.append, icon_applier=fakes.applier)
    assert result == "navegador" and fakes.browser == [URL] and fakes.spawned == [] and fakes.iconed == []
    assert "Edge não foi encontrado" in out.getvalue()
    assert len(boxes) == 1 and boxes[0][1] == "warning"         # escondido: o aviso vira janela


def test_spawn_failure_falls_back_to_the_browser():
    fakes = Fakes()

    def boom(argv):
        raise OSError("sem permissão")

    out = io.StringIO()
    result = janela.open_app(URL, out=out, edge="C:/Edge/msedge.exe", finder=fakes.finder,
                             focuser=fakes.focuser, spawner=boom, browser=fakes.browser.append)
    assert result == "navegador" and fakes.browser == [URL]
    assert "Não consegui abrir a janela própria" in out.getvalue()


def test_window_that_never_shows_is_reported_not_silent():
    fakes = Fakes(shown_after=10 ** 9)
    result, out = run(fakes, timeout=0.5)
    assert result == "aberta" and "não apareceu" in out and fakes.focused == [] and fakes.iconed == []


def test_find_window_ignores_the_same_title_from_another_profile(tmp_path):
    profile = tmp_path / "data" / "janela"
    lines = {10: '"msedge.exe" --app=x --user-data-dir=C:\\outro\\perfil',
             20: f'"msedge.exe" --app={URL} --user-data-dir={profile} --start-maximized'}
    assert janela.find_window(profile, candidates=[(1, 10), (2, 20)], commandline=lines.get) == 2
    assert janela.find_window(profile, candidates=[(1, 10)], commandline=lines.get) is None
    assert janela.find_window(profile, candidates=[], commandline=lines.get) is None


def test_find_edge_order_registry_then_program_files_then_path(tmp_path):
    exe = tmp_path / "pf86" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert janela.find_edge(registry=lambda: "C:/reg/msedge.exe", environ={}) == "C:/reg/msedge.exe"
    assert janela.find_edge(registry=lambda: None, environ={"ProgramFiles(x86)": str(tmp_path / "pf86")}) == str(exe)
    assert janela.find_edge(registry=lambda: None, environ={}, which=lambda n: "C:/p/msedge.exe") == "C:/p/msedge.exe"
    assert janela.find_edge(registry=lambda: None, environ={}, which=lambda n: None) is None


class FakeShell:
    """Mesmos métodos do `Win32Shell`, sem Win32: guarda o que foi posto em cada janela."""

    def __init__(self, fail_icons=False, fail_props=False):
        self.icons, self.props = {}, {}
        self.fail_icons, self.fail_props = fail_icons, fail_props
        self.set_icon_calls = self.set_prop_calls = 0

    def set_icons(self, hwnd, ico):
        self.set_icon_calls += 1
        if self.fail_icons:
            raise OSError("WM_SETICON recusado")
        self.icons[hwnd] = str(ico)

    def icons_match(self, hwnd, ico):
        return self.icons.get(hwnd) == str(ico)

    def set_properties(self, hwnd, props):
        self.set_prop_calls += 1
        if self.fail_props:
            raise OSError("property store recusado")
        self.props[hwnd] = dict(props)

    def get_properties(self, hwnd):
        return dict(self.props.get(hwnd, {}))


def test_icon_file_is_the_one_of_the_desktop_shortcut():
    ico = janela.icon_path()
    assert ico.name == "ai-cockpit.ico" and ico.is_file()
    shortcut = (janela.paths.project_root() / "scripts" / "criar-atalho.ps1").read_bytes().decode("utf-8")
    assert "ai-cockpit.ico" in shortcut


def test_icon_properties_group_the_window_apart_from_edge_with_a_relaunch_that_opens_the_cockpit():
    props = janela.icon_properties()
    assert props["id"] == janela.APP_ID and props["id"] != "MSEdge" and props["relaunch_name"] == "AI Cockpit"
    assert props["relaunch_icon"] == f"{janela.icon_path()},0"
    assert "wscript.exe" in props["relaunch_command"] and props["relaunch_command"].endswith('oculto.vbs" open')


def test_apply_icon_sets_window_icons_and_app_id_and_is_idempotent():
    shell = FakeShell()
    assert janela.apply_icon(55, shell) == {"icons": True, "properties": True}
    assert shell.icons[55] == str(janela.icon_path()) and shell.props[55]["id"] == janela.APP_ID
    assert janela.apply_icon(55, shell) == {"icons": True, "properties": True}
    assert (shell.set_icon_calls, shell.set_prop_calls) == (1, 1)       # já aplicado: não toca de novo
    shell.icons[55] = "icone-do-edge"                                    # o Edge trocou pelo favicon
    janela.apply_icon(55, shell)
    assert shell.icons[55] == str(janela.icon_path()) and shell.set_icon_calls == 2


def test_apply_icon_never_raises_and_reports_what_failed():
    assert janela.apply_icon(1, FakeShell(fail_icons=True)) == {"icons": False, "properties": True}
    assert janela.apply_icon(1, FakeShell(fail_props=True)) == {"icons": True, "properties": False}


def test_apply_icon_without_the_ico_file_does_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(janela, "icon_path", lambda: tmp_path / "nao-existe.ico")
    shell = FakeShell()
    assert janela.apply_icon(1, shell) == {"icons": False, "properties": False} and shell.set_icon_calls == 0


def test_cli_open_command_and_flags():
    args = cli.build_parser().parse_args(["open", "--hidden", "--port", "6000"])
    assert (args.command, args.hidden, args.port) == ("open", True, 6000)


def test_cli_open_runs_up_with_the_window_opener(monkeypatch):
    seen = {"ensured": []}
    monkeypatch.setattr(cli, "load_config", lambda: {"x": 1})
    monkeypatch.setattr(launcher, "up", lambda config, port, **kw: seen.update(
        kw, port=port, marked=cli.janela_watch.opening_in_progress()) or 0)
    monkeypatch.setattr(janela, "open_app",
                        lambda url, hidden=False: seen.setdefault("opened", (url, hidden)) and "aberta")
    monkeypatch.setattr(cli.janela_watch, "ensure", lambda port: seen["ensured"].append(port))
    assert cli.main(["open", "--hidden"]) == 0
    seen["opener"](URL)
    assert seen["opened"] == (URL, True) and seen["hidden"] is True and seen["port"] == 5297
    assert seen["ensured"] == [5297]                                    # modo janela: sobe o vigia
    assert seen["marked"] is True                                       # marcou "abrindo" antes do `up`...
    assert not cli.janela_watch.opening_in_progress()                   # ...e limpou ao terminar


def test_cli_open_in_browser_fallback_never_starts_the_watcher(monkeypatch):
    seen = {"ensured": []}
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(launcher, "up", lambda config, port, **kw: seen.update(kw) or 0)
    monkeypatch.setattr(janela, "open_app", lambda url, hidden=False: "navegador")
    monkeypatch.setattr(cli.janela_watch, "ensure", lambda port: seen["ensured"].append(port))
    cli.main(["open"])
    seen["opener"](URL)
    assert seen["ensured"] == []


@windows_only
def test_real_edge_window_is_found_focused_once_and_closes_clean(tmp_path, monkeypatch):
    """Abre de verdade (perfil temporário), abre de novo (não duplica), fecha (WM_CLOSE na janela
    achada, nunca por nome de processo)."""
    import ctypes
    import time
    if not janela.find_edge():
        pytest.skip("sem Edge")
    profile = tmp_path / "janela"
    monkeypatch.setattr(janela, "profile_dir", lambda: profile)
    page = tmp_path / "pagina.html"
    page.write_bytes(b"<!doctype html><title>AI Cockpit</title><body>teste 8.5")
    url = page.as_uri()
    out = io.StringIO()
    try:
        assert janela.open_app(url, out=out, timeout=40) == "aberta"
        mine = [c for c in janela._candidate_windows()
                if janela._same_dir(janela._process_commandline(c[1]), profile)]
        assert len(mine) == 1
        assert janela.open_app(url, out=out, timeout=40) == "focada"
        hwnd = janela.find_window(profile)
        assert hwnd and ctypes.windll.user32.IsZoomed(hwnd)
        # ícone do cockpit na janela (lido de volta do Windows) e AppUserModelID próprio
        shell = janela.Win32Shell()
        assert janela.apply_icon(hwnd, shell) == {"icons": True, "properties": True}
        assert janela.icon_applied(hwnd, shell)
        props = shell.get_properties(hwnd)
        assert props["id"] == janela.APP_ID and props["relaunch_name"] == "AI Cockpit"
        assert props["relaunch_icon"] == f"{janela.icon_path()},0"
        assert janela.window_exists(hwnd)
    finally:
        hwnd = janela.find_window(profile)
        if hwnd:
            ctypes.windll.user32.PostMessageW(hwnd, 0x10, 0, 0)
            time.sleep(3)
        assert janela.find_window(profile) is None
    assert not janela.window_exists(hwnd)
