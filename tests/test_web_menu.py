"""Story 9.3 (parte da tela): o botão direito da árvore, atalhos, abas especiais e "Abrir ao lado".
O comportamento de ponta a ponta foi passado num Edge headless (ver o relatório); aqui as garantias estáticas."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")


def fn(name, nxt):
    return JS[JS.index(f"function {name}("):JS.index(nxt)]


def test_menu_has_every_item_with_cursor_shortcuts():
    menu = fn("treeMenuItems", "function closeTreeMenu(")
    for label in ("Abrir preview", "Abrir ao lado", "Abrir no navegador", "Abrir com…", "Revelar no Explorador",
                  "Abrir no terminal", "Selecionar para comparar", "Comparar com o selecionado",
                  "Adicionar arquivo ao chat", "Adicionar arquivo a um novo chat", "Achar referências",
                  "Abrir linha do tempo", "Recortar", "Copiar", "Colar", "Copiar caminho", "Copiar caminho relativo",
                  "Renomear…", "Excluir", "Novo arquivo", "Nova pasta", "Achar nesta pasta"):
        assert f'"{label}' in menu, label
    for key in ('"Shift+Alt+R"', '"Shift+Alt+C"', 'CTRL + "Shift+V"', 'CTRL + "Shift+Alt+C"', '"F2"', '"Delete"',
                'CTRL + "X"', 'CTRL + "C"', 'CTRL + "V"'):
        assert key in menu, key
    assert 'kind === "dir"' in menu and 'kind === "root"' in menu  # menu da pasta e da raiz


def test_shortcuts_work_on_the_selected_item_not_only_from_the_menu():
    keys = JS[JS.index("function treeKeys("):][:3600]
    for ident in ('"F2"', '"Delete"', "actCutCopy", "actPaste", "actCopyPath(sel.rel, mod)", 'actServer("reveal"', "actPreview", "ContextMenu"):
        assert ident in keys, ident
    assert 'tree.addEventListener("keydown", treeKeys)' in JS
    assert 'closeTreeMenu(true)' in JS[JS.index('ev.key === "Escape") { closePopup()'):][:140]  # Esc fecha o menu


def test_menu_stays_on_screen_and_closes_outside():
    menu = fn("openTreeMenu", "// Atalhos com o item")
    assert "window.innerWidth - w - 4" in menu and "window.innerHeight - h - 4" in menu
    assert 'document.addEventListener("pointerdown", m.away, true)' in menu
    assert 'ev.key === "Escape"' in menu


def test_server_calls_use_the_new_endpoints_and_in_page_dialogs_only():
    assert 'api("POST", "/api/files/" + action' in JS
    for ep in ("/api/files/refs", "/api/files/history", "/api/files/at"):
        assert ep in JS, ep
    for action in ('"new"', '"rename"', '"delete"', '"copy"', '"move"', '"reveal"', '"open-with"', '"open-browser"', '"terminal"'):
        assert action in JS, action
    assert not re.search(r"(?<![\w.])(?:window\.)?(?:confirm|alert|prompt)\s*\(", JS)
    assert "askText(" in JS and "askChoice(" in fn("actDelete", "// ---- o menu")


def test_delete_warns_about_unsaved_tabs_and_rename_keeps_tabs():
    delete = fn("actDelete", "// ---- o menu")
    assert "isDirty" in delete and "alterações não salvas" in delete and "Lixeira" in delete
    remap = fn("remapTabs", "function tabsUnder(")
    assert "f.key = absKey(f.root, f.path)" in remap and "g.tabs[at] = f.key" in remap
    assert "remapTabs(" in fn("actPaste", "async function actNew(") and "remapTabs(" in fn("actRename", "async function actDelete(")


def test_compare_and_timeline_use_the_vendored_diff_library_without_cdn():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('src="vendor/diff.min.js"') < html.index('src="tabs.js"')
    assert "window.Diff.diffLines" in JS
    assert "openCommitDiff" in JS and "&rev=" in JS
    # abas especiais são só leitura e não voltam ao reabrir
    assert "readonly: true" in fn("openSpecial", "function splitLines(") and "f.kind) continue" in fn("saveTabs", "function newFileRecord(")


def test_open_to_side_uses_two_groups_and_collapses_when_empty():
    assert "function addGroup()" in JS and "function collapseEmptyGroups()" in JS
    side = fn("actSide", "async function actServer(")
    assert "sideTab(f)" in side
    assert "addGroup()" in fn("sideTab", "async function actSide(") and "relocateTab(f, dst, undefined, true)" in fn("sideTab", "async function actSide(")
    assert "groups.length > 1" in fn("removeTab", "function saveActive(")
    assert ".reader-split" in CSS and ".pane + .pane" in CSS


def test_add_to_chat_inserts_the_path_in_the_focused_composer():
    ins = fn("insertIntoComposer", "function actAddToChat(")
    assert "setSelectionRange" in ins and "autosizeComposer(view)" in ins
    assert "return view" in JS[JS.index("function mountChat("):][:400] and "return mountChat(chat, n)" in JS


# ---------------------------------------------------------------- Story 10.5

def test_tab_menu_is_wired_to_the_same_actions_and_the_pure_model():
    tab = fn("tabMenuItems", "function openTabMenu(")
    assert "Tabs.menuModel(" in tab
    for ident in ("closeFile(f)", "closeMany(", "actServer(\"reveal\"", "actServer(\"open-browser\"", "openInEditor(f)", "sideTab(f)",
                  "previewFile(f)", "renameCommit(", "actShowInTree(", "actCompareSelect(", "actCompareWith(", "actAddToChat(",
                  "actAddToNewChat(", "actTimeline(", "copyToClipboard("):
        assert ident in tab, ident
    assert 'tab.addEventListener("contextmenu"' in JS and "openTabMenu(ev.clientX, ev.clientY, f, main)" in JS
    assert "custom ? custom.items : treeMenuItems(target)" in fn("openTreeMenu", "// Atalhos com o item")  # um só menu


def test_closing_many_tabs_asks_per_dirty_tab_in_page_and_stops_on_cancel():
    many = fn("closeMany", "function removeTab(")
    assert "await closeFile(f)" in many and "return false" in many
    assert "askChoice(" in fn("closeFile", "async function closeMany(")
    tab = fn("tabMenuItems", "function openTabMenu(")
    assert "closeSaved: () =>" in tab and "!isDirty(x)" in tab  # salvas fecham sem perguntar


def test_copy_shows_a_small_tick_next_to_the_item_not_the_yellow_banner():
    clip = fn("copyToClipboard", "function treeButton(")
    assert "flashTick(anchor" in clip
    assert 'notice("O navegador não deixou copiar' in clip and '"error"' in clip  # erro continua em vermelho na faixa
    assert "notice(okText" not in clip
    cc = fn("actCutCopy", "async function actPaste(")
    assert "flashTick(" in cc and "✓ recortado" in cc and "✓ copiado" in cc and "notice(" not in cc
    assert "notice(" not in fn("actCopyPath", "// Renomear no próprio nome")
    tick = fn("flashTick", "function treeAnchor(")
    assert "TICK_MS" in JS and "const TICK_MS = 1500" in JS and "textContent" not in tick  # texto vai por el(..., {text})
    assert ".ok-tick" in CSS


def test_rename_from_tab_and_tree_share_one_commit_and_tab_actions_pass_their_own_root():
    assert "renameCommit(rel, kind, to" in fn("actRename", "async function renameCommit(")
    assert "remapTabs(rel, res.path)" in fn("renameCommit", "// Mostrar na árvore")
    assert "root ? { rel, root } : { rel }" in fn("actServer", "function actCompareSelect(")
