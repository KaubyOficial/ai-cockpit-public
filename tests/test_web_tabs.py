"""Story 9.2: abas de arquivo do leitor. O estado das abas (web/tabs.js) é testado de verdade no node
(tests/js/tabs.test.js); aqui também as garantias estáticas da tela (sem confirm(), tudo via helpers, etc.)."""
import http.client
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from cockpit import logsetup, server

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"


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


def _fn(js, name, nxt):
    return js[js.index(f"function {name}("):js.index(nxt)]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_tab_state_unit_tests_pass_in_node():
    result = subprocess.run(["node", str(ROOT / "tests" / "js" / "tabs.test.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL" not in result.stdout
    passed, total = re.search(r"(\d+)/(\d+) passaram", result.stdout).groups()
    assert passed == total and int(total) >= 10


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_tabs_js_passes_node_check():
    result = subprocess.run(["node", "--check", str(WEB / "tabs.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_tabs_js_is_loaded_before_app_js_and_served(live):
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('src="tabs.js"') < html.index('src="app.js"')
    conn = http.client.HTTPConnection("127.0.0.1", live, timeout=15)
    try:
        conn.request("GET", "/tabs.js")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200 and "javascript" in (resp.getheader("Content-Type") or "")
    finally:
        conn.close()
    assert body == (WEB / "tabs.js").read_bytes()


def test_tabs_js_is_pure_and_offline():
    text = (WEB / "tabs.js").read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text
    for banned in ("document.", "innerHTML", "localStorage", "fetch(", "eval(", "confirm("):
        assert banned not in text, banned


def test_app_never_uses_browser_dialogs():
    """Regra do épico 09: confirmação sempre dentro da página (askChoice), nunca confirm()/alert()/prompt()."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for banned in ("confirm", "alert", "prompt"):
        assert not re.search(r"(?<![\w.])(?:window\.)?" + banned + r"\s*\(", js), banned
    ask = _fn(js, "askChoice", "// ---- grupo de abas de arquivo")
    assert "showModal()" in ask and '"cancel"' in ask  # Esc cancela


def test_closing_dirty_tab_offers_save_discard_cancel():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    close = _fn(js, "closeFile", "function saveActive(")
    for ident in ('id: "save"', 'id: "discard"', 'id: "cancel"', "isDirty(f)", "await saveFile(f, false)"):
        assert ident in close, ident
    assert "if (isDirty(f)) return false;" in close  # salvar que falha (409) não fecha a aba


def test_tab_bar_has_dirty_dot_close_middle_click_and_drag():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    bar = _fn(js, "renderFileTabs", "async function openFile(")
    for ident in ("tab-dirty", '"●"', "tab-close", "auxclick", "ev.button !== 1", "draggable: true", "dragstart", "drop", "bar.scrollLeft"):
        assert ident in bar, ident
    assert "FILE_DRAG_TYPE" in js and "slice(0," not in bar  # sem limite de abas


def test_keyboard_ctrl_w_ctrl_tab_and_alt_fallbacks():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    keys = js[js.index("function readerKeys("):][:1700]
    for ident in ('key === "w"', '"Tab"', '"PageDown"', '"PageUp"', "closeFile(f)", "activateFile(next)"):
        assert ident in keys, ident
    assert 'document.addEventListener("keydown", readerKeys)' in js


def test_tabs_are_saved_per_folder_in_local_storage_and_restored():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert 'LS_FILE_TABS = "aicockpit.file-tabs.v1"' in js
    assert "lsSet(LS_FILE_TABS" in js and "lsGet(LS_FILE_TABS" in js  # helpers com try/catch
    assert "restoreTabsForRoot(" in _fn(js, "setEditorRoot", "async function listDir(")
    assert "restoreTabsForRoot(ed.root)" in js[js.index("async function restoreLayout("):]
    # arquivo que sumiu do disco abre como "não existe mais" (404), sem derrubar a aba
    ensure = _fn(js, "ensureLoaded", "async function activateFile(")
    assert "err.status === 404" in ensure and "f.missing = true" in ensure
    assert "Arquivo não existe mais" in js


def test_disk_change_reloads_clean_tabs_and_leaves_dirty_ones_to_the_409():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    check = _fn(js, "checkOpenFiles", "// Vigia o disco")
    assert "isDirty(f)" in check and "fileFromResponse(f.root, f.path, data, f)" in check
    assert "o.noteDirty !== false" in check  # vigia periódico não mexe em quem tem alteração local
    watch = _fn(js, "startDiskWatch", "// Teclas do leitor")
    assert "DISK_CHECK_MS" in watch and "!isDirty(f)" in watch and "noteDirty: false" in watch
    # salvar com alteração local segue o 409 de sempre
    assert "err.status === 409" in _fn(js, "saveFile", "async function reloadFile(")


def test_each_tab_keeps_view_scroll_and_unsaved_text():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    rec = _fn(js, "newFileRecord", "// Abas guardadas da pasta")
    for field in ("view:", "scroll: 0", "previewScroll: 0", "cursor: 0", "draft:", "base:"):
        assert field in rec, field
    stash = js[js.index("function stashActive("):][:600]
    assert "f.previewScroll" in stash and "f.scroll" in stash and "f.cursor" in stash
    assert "e.text.value = f.draft" in _fn(js, "showFile", "// ---- cor de sintaxe")


def test_tab_state_is_a_group_object_so_a_second_group_can_be_added():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "groups: [Tabs.createGroup()]" in js and "function curGroup()" in js and "function groupOf(" in js
