"""Story 9.6 (tela): "só conversa", modo `ask` na linha de config, faixa `no_tools` e os passos das ferramentas.
O comportamento ponta a ponta (SSE falso no Edge headless) está no relatório; aqui as garantias estáticas."""
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")


def fn(name, nxt):
    return JS[JS.index(f"function {name}("):JS.index(nxt)]


def test_chat_only_label_only_when_the_chat_can_edit_and_the_backend_has_no_tools():
    helper = fn("chatOnly", "function renderControls(")
    assert "canEdit(chat)" in helper and "cfg.tools === false" in helper
    assert "chatOnly(view.chat, id)" in fn("renderBackends", "function folderName(")
    assert "b-chat-only" in fn("renderBackends", "function folderName(") and ".b-chat-only" in CSS
    assert '"só conversa"' in fn("renderCfgLine", "function closeCfg(")


def test_ask_mode_is_shown_in_the_config_line_and_counts_as_editing():
    assert 'mode === "ask" ? "pode editar pedindo"' in fn("modeLabel", "// Decisão 5.3")
    assert "canEdit(view.chat)" in fn("renderCfgLine", "function closeCfg(") and "canEdit(view.chat)" in JS[JS.index("async function checkFilesAfterRun("):][:200]
    controls = fn("renderControls", "function renderBackends(")
    assert "canEdit(chat)" in controls


def test_no_tools_notice_becomes_a_banner_before_the_answer():
    handle = JS[JS.index('case "notice":'):JS.index('case "handoff":')]
    assert 'ev.kind === "no_tools"' in handle and "view.els.banner.hidden = false" in handle and "bannerText.textContent = ev.text" in handle
    assert 'addNote(view, ev.text, "warn")' in handle  # fica também no texto do chat


def test_tool_steps_have_proper_labels_and_refusals_are_never_shown_as_done():
    tool = fn("handleTool", "async function checkFilesAfterRun(")
    for text in ('"listou "', "buscou “", '"leu "', '"moveu "', "para a Lixeira", '"recusado — "'):
        assert text in tool, text
    refused = tool[tool.index("recusado:"):tool.index("scheduleTreeRefresh(view);")]
    assert '"error"' in refused and "return;" in refused and "editedFiles" not in refused
    assert tool.index("recusado") < tool.index("EDIT_TOOL_RE.test(name) && file")  # a recusa vem antes de qualquer "editou"
    assert "a pasta do projeto" in tool


def test_handoff_via_tools_reads_well():
    handoff = JS[JS.index('case "handoff":'):JS.index('case "memory":')]
    assert "ev.chars" in handoff and '" caracteres via " + ev.via' in handoff
