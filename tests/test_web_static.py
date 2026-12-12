"""A tela estática (Épico 05): arquivos existem, o servidor os serve, nada de rede externa,
JS sintaticamente válido e sem HTML montado com dados (XSS)."""
import http.client
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from cockpit import logsetup, server

WEB = Path(__file__).resolve().parent.parent / "web"
FILES = ("index.html", "app.js", "style.css")


@pytest.fixture
def live():
    """Servidor de verdade (lê a config do disco), numa porta livre escolhida pelo sistema."""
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


def fetch(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type") or "", resp.read()
    finally:
        conn.close()


@pytest.mark.parametrize("name", FILES)
def test_web_files_exist_and_are_utf8(name):
    path = WEB / name
    assert path.is_file(), f"falta web/{name}"
    data = path.read_bytes()
    assert data, f"web/{name} está vazio"
    data.decode("utf-8")  # UnicodeDecodeError derruba o teste


def test_index_declares_charset_and_loads_the_other_two():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<meta charset="utf-8">' in html
    assert 'src="app.js"' in html and 'href="style.css"' in html


def test_server_serves_index_and_assets(live):
    status, ctype, body = fetch(live, "/")
    assert status == 200 and ctype.startswith("text/html")
    assert body == (WEB / "index.html").read_bytes()
    for name, kind in (("app.js", ("javascript",)), ("style.css", ("text/css",))):
        status, ctype, body = fetch(live, "/" + name)
        assert status == 200, name
        assert any(k in ctype for k in kind), (name, ctype)
        assert body == (WEB / name).read_bytes()


@pytest.mark.parametrize("name", FILES)
def test_no_absolute_urls_anywhere(name):
    """NFR1: funciona offline. Nenhum arquivo cita endereço http(s); a tela só usa caminhos
    relativos (mesma origem)."""
    text = (WEB / name).read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text


def test_no_protocol_relative_or_external_loads():
    for name in FILES:
        text = (WEB / name).read_text(encoding="utf-8")
        assert not re.search(r"""(?:src|href)\s*=\s*["']\s*//""", text), name
        assert "@import" not in text and "url(//" not in text, name


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_app_js_passes_node_check():
    result = subprocess.run(["node", "--check", str(WEB / "app.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


INNER_HTML = re.compile(r"\.innerHTML\s*(\+?)=(?!=)([^\n]*)")


def html_assignments_not_empty(text):
    """Atribuições a .innerHTML que NÃO são a string vazia constante."""
    return [m.group(0) for m in INNER_HTML.finditer(text)
            if m.group(1) or m.group(2).strip() not in ('"";', "'';", '""', "''")]


def test_innerhtml_check_catches_what_it_should():
    assert html_assignments_not_empty('box.innerHTML = "";') == []
    assert html_assignments_not_empty("box.innerHTML = '';") == []
    assert html_assignments_not_empty("box.innerHTML = text;")
    assert html_assignments_not_empty('box.innerHTML += "";')
    assert html_assignments_not_empty('box.innerHTML = "<b>" + x;')


def test_app_js_never_builds_html_from_data():
    """XSS: resposta do modelo e conteúdo de arquivo só entram por textContent/createTextNode."""
    text = (WEB / "app.js").read_text(encoding="utf-8")
    assert html_assignments_not_empty(text) == []
    for banned in ("outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function("):
        assert banned not in text, banned


def test_app_js_keeps_local_storage_inside_try():
    """O layout vai ao localStorage só dentro de try/catch (a página roda sem ele)."""
    text = (WEB / "app.js").read_text(encoding="utf-8")
    for call in ("localStorage.getItem", "localStorage.setItem"):
        for m in re.finditer(re.escape(call), text):
            before = text[max(0, m.start() - 120):m.start()]
            assert "try {" in before, f"{call} fora de try"


# ---------------------------------------------------------------- Story 8.1: layout fixo em "L"

def test_layout_has_no_header_and_no_area_buttons():
    """8.1: sem cabeçalho e sem os botões Chat 1/2/3/Arquivos; o que era global mora na barra de arquivos."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "<header" not in html and "area-toggles" not in html and 'class="toggle"' not in html
    for gone in ("area-toggles", "toggleArea", "applyGrid", "filesOpen", "hide-area", "status-read"):
        assert gone not in js, gone
    for ident in ("quota-btn", "memory-global", "open-count", "open-settings", "files-top"):
        assert ident in js, ident
        assert f'id="{ident}"' not in html  # nascem dentro da área de arquivos, não do HTML


def test_layout_grid_is_chats_reader_and_full_height_files_column():
    """9.1: chat 1 | leitor em cima, chat 2 | chat 3 embaixo, arquivos à direita de cima a baixo."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "1: [1, 1, 1], reader: [1, 2, 1], 2: [2, 1, 1], 3: [2, 2, 1], files: [1, 3, 2]" in js
    grid = css[css.index("#grid {"):]
    grid = grid[:grid.index("}")]
    assert "minmax(0, 1fr) minmax(0, 1fr) var(--files-w" in grid and "repeat(2, minmax(0, 1fr))" in grid
    # o leitor e a coluna de arquivos são áreas próprias; o leitor não mora mais dentro da coluna de arquivos
    assert "ui.grid.append(ui.readerArea, ui.filesArea)" in js
    assert "files-main" not in js and "files-head" not in js and "editor-pane" not in js


def test_files_column_top_has_all_buttons_and_path_below():
    """9.1: no topo da coluna, cota/memória/chats/⚙ + escolher…/atualizar/seguir/Cursor; caminho logo abaixo."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    col = _fn(js, "buildFilesArea", "function buildReaderArea(")
    for part in ("quotaBtn", "memoryBox", "countBox", "settingsBtn", "pickBtn", "refreshBtn", "followLabel", "cursorBtn"):
        assert part in col, part
    assert col.index("filesTop, actions, pathRow, tree") > 0
    assert "rootInput.title = " in js or "rootInput.title" in js  # caminho inteiro no hover
    assert "scrollLeft = input.scrollWidth" in js  # cortado no início
    quota = _fn(js, "toggleQuota", "async function refreshMemoryGlobal(")
    assert "document.body.append(ui.quotaPop)" in quota  # a coluna é estreita e corta o painel


def test_balance_text_only_in_quota_list():
    """8.1: saldo/tokens só no ícone de cota; o botão de cada chat só tem o nome do backend."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "b-bal" not in js and "b-bal" not in css
    row = js[js.index("function renderBackends(view)"):js.index("function folderName(")]
    assert "fmtUsed" not in row and "saldo" not in row
    assert "fmtUsed(entry)" in js[js.index("function quotaRows()"):js.index("function closeQuota()")]


# ---------------------------------------------------------------- Story 8.2: chat enxuto

def _fn(js, name, nxt):
    return js[js.index(f"function {name}("):js.index(nxt)]


def test_chat_header_is_one_line_plus_gear_and_config_panel():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    panel = _fn(js, "buildPanel", "function restoreScroll(")
    # o cabeçalho do chat: linha + ⚙ (+ memória); a fileira de backends vive DENTRO do painel de config
    assert 'class: "cfg-bar"' in panel and 'class: "cfg-line"' in panel and "u2699" in panel
    assert panel.index("cfgBar, cfgPanel") < panel.index("banner, messages, composer")
    assert "backendRow" in panel[panel.index("const cfgPanel"):panel.index("const bannerText")]
    for part in ("paidLabel", "modeSw", "dirRow", "delBtn", "modelNote"):
        assert part in panel[panel.index("const cfgPanel"):panel.index("const bannerText")], part
    assert "dir-actions" in panel  # espaço onde a 8.3 põe o "escolher…"
    assert 'class: "controls-row"' not in js


def test_config_line_shows_real_backend_and_closes_on_esc_and_outside():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    line = _fn(js, "renderCfgLine", "function closeCfg(")
    assert "view.liveBackend || view.chat.backend" in line  # mostra quem de fato respondeu
    labels = js[js.index("function modeLabel("):js.index("// Decisão 5.3")]
    assert "só ler" in labels and "pode editar" in labels and "grátis" in line and "modeLabel(view.chat.mode)" in line
    assert 'ev.key === "Escape"' in js and "closeCfg()" in js[js.index('ev.key === "Escape") { closePopup()'):][:120]
    assert 'addEventListener("pointerdown", ui.cfgAway, true)' in js


def test_new_chat_is_direct_and_inherits_and_old_chats_live_in_menu():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "openAddPopup" not in js and "Backend do chat novo" not in js and "createChat" not in js
    new = _fn(js, "newChat", "async function openSavedChat(")
    assert "inheritSource" in new and "paid: false" in new and "mode: srcMode" in new  # 9.7: herda o modo do chat em foco
    assert "srcCfg.paid" in new and "pickDefaultBackend" in new  # backend pago/desligado não é herdado
    assert "abrir antigo…" in js and "function openOldPopup(" in js
    assert "loadSavedList" in _fn(js, "openOldPopup", "async function loadSavedList(")
    assert "<select" not in _fn(js, "openOldPopup", "async function loadSavedList(")


def test_composer_grows_from_2_to_4_lines_then_scrolls_and_resets_on_send():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert "COMPOSER_MIN_ROWS = 2" in js and "COMPOSER_MAX_ROWS = 4" in js
    assert 'overflowY = content > max + 1 ? "auto" : "hidden"' in js
    send = js[js.index('const typed = text;'):][:300]
    assert 'view.els.input.value = "";' in send and "autosizeComposer(view)" in send
    assert "autosizeComposer(view); updateSlash(view)" in js  # o campo cresce a cada tecla
    assert "max-height: 40vh" not in css and "resize: none" in css


# ---------------------------------------------------------------- Story 8.4 (parte sem bibliotecas): divisória

def test_files_column_width_is_dragged_from_left_edge_and_saved_in_try():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert 'LS_FILES_W = "aicockpit.files-width.v1"' in js
    assert "lsSet(LS_FILES_W" in js and "lsGet(LS_FILES_W" in js  # sempre via helpers com try/catch
    assert "setPointerCapture" in js and "ArrowLeft" in js and "ArrowRight" in js
    assert 'setProperty("--files-w"' in js
    assert ".files-resizer {" in css and "col-resize" in css and "left: 0;" in css[css.index(".files-resizer {"):][:200]
    # a divisória lista|leitor do Épico 08 saiu
    for gone in ("LS_TREE_W", "setupSplitter", "class: \"splitter\"", ".splitter"):
        assert gone not in js and gone not in css, gone


# ---------------------------------------------------------------- Story 8.4: leitor com cor + preview sanitizado

VENDOR = WEB / "vendor"
VENDOR_FILES = ("markdown-it.min.js", "purify.min.js", "highlight.min.js", "powershell.min.js",
                "github.min.css", "github-dark.min.css", "diff.min.js")
VENDOR_LICENSES = ("LICENSE-markdown-it.txt", "LICENSE-dompurify.txt", "LICENSE-highlight.js.txt", "LICENSE-jsdiff.txt")


def test_vendor_files_are_documented_with_version_license_and_matching_sha256():
    import hashlib
    doc = (VENDOR / "VENDOR.md").read_text(encoding="utf-8")
    for name in VENDOR_FILES + VENDOR_LICENSES:
        data = (VENDOR / name).read_bytes()
        assert data, name
        assert hashlib.sha256(data).hexdigest() in doc, f"SHA-256 de {name} não confere com o VENDOR.md"
    for needle in ("markdown-it", "15.0.3", "dompurify", "3.4.17", "11.12.0", "MIT", "BSD-3-Clause", "Apache-2.0", "jsdiff", "5.2.0"):
        assert needle in doc, needle
    assert "SPDX" in doc


def test_vendor_scripts_load_locally_before_app_js_and_no_cdn():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html)
    for ref in refs:
        assert not re.match(r"(?:[a-z]+:)?//", ref), f"referência externa no index.html: {ref}"
    order = [html.index(f'src="vendor/{n}"') for n in ("markdown-it.min.js", "purify.min.js", "highlight.min.js")]
    assert order == sorted(order) and max(order) < html.index('src="app.js"')
    assert 'href="vendor/github.min.css" media="(prefers-color-scheme: light)"' in html
    assert 'href="vendor/github-dark.min.css" media="(prefers-color-scheme: dark)"' in html


def test_vendor_served_by_the_server(live):
    for name in ("markdown-it.min.js", "purify.min.js", "highlight.min.js", "github.min.css"):
        status, _ctype, body = fetch(live, "/vendor/" + name)
        assert status == 200 and body == (VENDOR / name).read_bytes(), name


def test_preview_output_is_always_sanitized_and_links_and_images_are_inert():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    render = js[js.index("function renderPreview("):js.index("function applyFileView(")]
    assert "DOMPurify.sanitize(md.render(f.draft), PURIFY_PREVIEW)" in render
    assert js.count("md.render(") == 1  # md.render só aparece dentro do sanitize
    purify = js[js.index("const PURIFY_PREVIEW"):js.index("function renderPreview(")]
    forbidden = purify.split("FORBID_ATTR")[0]
    for banned in ('"img"', '"script"', '"iframe"', '"style"', '"svg"', '"form"', '"object"', '"embed"'):
        assert banned in forbidden, banned
    assert "RETURN_DOM_FRAGMENT: true" in purify
    assert 'node.setAttribute("rel", "noopener noreferrer")' in purify and 'removeAttribute("href")' in purify
    assert "/^(https?:|mailto:)/i" in purify
    assert "md.renderer.rules.image" in js  # imagens viram texto, nada é buscado
    # o highlight do código também passa pelo sanitizador e entra como nós (sem innerHTML)
    paint = js[js.index("function paintMirror("):js.index("let mirrorQueued")]
    assert "DOMPurify.sanitize(html" in paint and ".innerHTML" not in paint


def test_code_color_only_for_editable_files_below_size_cap():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    mode = js[js.index("function colorMode("):js.index("function paintMirror(")]
    assert "f.readonly || f.binary" in mode and "HL_MAX_CHARS" in mode
    assert "HL_MAX_CHARS = 100000" in js
    table = js[js.index("const LANG_BY_EXT"):js.index("};", js.index("const LANG_BY_EXT"))]
    for ext in ("md:", "py:", "js:", "ts:", "json:", "yml:", "ps1:", "sh:", "css:", "html:", "toml:", "ini:", "sql:"):
        assert ext in table, ext
    # salvar com 409 continua como antes (a mesma rota e o mesmo tratamento)
    assert 'api("PUT", "/api/files"' in js and "err.status === 409" in js


# ---------------------------------------------------------------- Story 8.3 (UI): "escolher…"

def test_pick_folder_ui_uses_dedicated_request_and_counts_as_a_connection():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    pick = js[js.index("async function pickFolder("):js.index("function renderPickButtons(")]
    assert 'rawRequest("POST", "/api/pick-folder", {}, PICK_TIMEOUT_MS)' in pick  # fora da fila: não trava o resto
    assert "api(" not in pick
    assert "runningCount() >= MAX_STREAMS" in pick and "ui.picking" in pick
    send = js[js.index("async function sendMessage("):][:300]
    assert "ui.picking" in send  # o diálogo segura 1 das 6 conexões
    assert js.count("makePickButton(") >= 3  # painel ⚙ do chat e barra de arquivos (+ a definição)


def test_new_chat_default_folder_is_last_picked_not_recent_list_and_cli_without_folder_asks():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    new = js[js.index("async function newChat("):js.index("async function openSavedChat(")]
    assert "state.lastPicked" in new and "recentDirs" not in new
    assert '"/api/pick-folder/last"' in js and "state.lastPicked = data.path" in js
    assert "NEEDS_DIR_RE" in js and "askForFolder(view)" in js
    stream = js[js.index("async function openStream("):js.index("async function sendMessage(")]
    assert "needsDir" in stream  # o 409 "precisa de uma pasta" não é tratado como "chat ocupado"


# ---------------------------------------------------------------- Story 8.6 (UI): skills com "/" e conectores

def test_slash_popup_lists_commands_filters_and_completes_without_sending():
    """9.5: a lista vem de /api/commands (por chat), em seções, com o filtro em web/commands.js."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert '"/api/commands?chat="' in js and "encodeURIComponent(view.id)" in js
    assert "COMMANDS_TTL_MS" in js and "state.skillCache" in js  # lista reaproveitada, sem refetch a cada tecla
    key = js[js.index("function slashKey("):js.index("// ---- comandos do cockpit")]
    assert '"ArrowDown"' in key and '"ArrowUp"' in key and '"Tab"' in key and '"Escape"' in key
    # Enter com a lista aberta completa e é consumido; só com o nome já inteiro no campo ele segue para o envio
    assert 'ev.key === "Enter"' in key and "completeSlash(view, sl.index)" in key and "return true" in key
    assert 'typed === "/" + s.name' in key
    keydown = js[js.index('input.addEventListener("keydown"'):][:200]
    assert keydown.index("slashKey(view, ev)") < keydown.index('ev.key === "Enter"')
    assert "window.CockpitCommands.filter(list, now.query)" in js and "slice(0, SLASH_MAX_ITEMS)" not in js
    assert "slashToken(" in js
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".slash-pop {" in css and "overflow-y: auto" in css[css.index(".slash-pop {"):][:400]


def test_mcp_toggle_only_for_mcp_backends_with_warning_and_patch():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "data.mcp_backends" in js and "data.mcp_warning" in js
    line = js[js.index("function renderCfgLine("):js.index("// Painel de config")]
    assert "state.mcpBackends.includes(view.chat.backend)" in line and "e.mcpWarn.textContent = state.mcpWarning" in line
    assert '"conectores"' in line and "view.chat.mcp === true" in line
    assert 'api("PATCH", "/api/chats/" + view.id, { mcp: on })' in js
    assert "conectores (Drive, Docs)" in js


def test_stream_notice_event_is_shown_in_the_chat():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    handler = js[js.index("function handleEvent("):js.index("function handleTool(")]
    assert 'case "notice":' in handler and "addNote(view, ev.text" in handler
