"""Story 9.7 (tela): modos no ⚙, cartão de permissão e "não pede" do Codex. O comportamento ponta a ponta (SSE falso,
cliques, POST conferido, 404, recarregar com pending_approvals) foi passado num Edge headless (ver o relatório)."""
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")


def fn(name, nxt):
    return JS[JS.index(f"function {name}("):JS.index(nxt)]


def test_gear_has_the_three_modes_and_sends_the_right_value():
    panel = fn("buildPanel", "function restoreScroll(")
    for text in ('text: "só ler"', 'text: "pode editar pedindo"', 'text: "pode editar sem pedir"'):
        assert text in panel, text
    assert 'setMode(view, "read")' in panel and 'setMode(view, "ask")' in panel and 'setMode(view, "edit")' in panel
    controls = fn("renderControls", "function renderBackends(")
    assert "e.askBtn.setAttribute" in controls and 'chat.mode === "ask"' in controls
    assert 'ask: "modo: pode editar pedindo' in fn("setMode", "async function pickFolder(") or 'ask: "modo: pode editar pedindo' in JS


def test_config_line_shows_the_mode_and_the_always_allowed_kinds():
    line = fn("renderCfgLine", "function closeCfg(")
    assert "modeLabel(view.chat.mode)" in line and "allow_always" in line and "sempre: " in line
    assert '"pode editar pedindo"' in fn("modeLabel", "// Decisão 5.3") and '"pode editar sem pedir"' in fn("modeLabel", "// Decisão 5.3")


def test_new_chat_inherits_the_mode_of_the_focused_chat():
    new = fn("newChat", "async function openSavedChat(")
    assert "src.chat.mode" in new and "mode: srcMode" in new and '["read", "ask", "edit"]' in new


def test_codex_in_ask_mode_is_marked_before_sending():
    assert 'chat.mode === "ask" && id === "codex"' in fn("noAsk", "function renderControls(")
    buttons = fn("renderBackends", "function folderName(")
    assert "noAsk(view.chat, id)" in buttons and '"não pede"' in buttons
    assert '"não pede permissão"' in fn("renderCfgLine", "function closeCfg(")


def test_approval_card_has_three_buttons_diff_or_command_and_posts_the_answer():
    card = fn("renderApprovalCard", "// pedidos que ficaram sem resposta")
    for text in ('text: "Permitir"', 'text: "Permitir sempre neste chat"', 'text: "Negar"'):
        assert text in card, text
    assert '"/api/chats/" + view.id + "/approval"' in card and "{ id: ev.id, answer: choice }" in card
    for answer in ('answer("allow")', 'answer("allow_always")', 'answer("deny")'):
        assert answer in card, answer
    assert "ev.diff" in card and "ev.detail" in card and "ev.title" in card
    assert "err.status === 404" in card and "card.box.remove()" in card  # já respondido/parado: o cartão sai
    assert "b.disabled = true" in card  # sem clique duplo
    assert '"negado"' in card and '"permitido"' in card
    assert "innerHTML" not in card


def test_card_content_never_becomes_html():
    section = JS[JS.index("function approvalDiffNodes("):JS.index("// ------------------------------------------------------------------ envio")]
    assert "innerHTML" not in section and "textContent" in section or 'text: ' in section
    diff = fn("approvalDiffNodes", "function setCardState(")
    assert 'class: "dl "' in diff and "text:" in diff
    assert ".approval-diff .add" in CSS and ".approval-diff .del" in CSS


def test_approval_events_pending_cards_and_stop_are_wired():
    handle = JS[JS.index('case "approval":'):JS.index('case "delta":')]
    assert "renderApprovalCard(view, ev)" in handle
    assert "syncApprovals(view, chat.pending_approvals)" in fn("createView", "function renderControls(")
    assert "syncApprovals(view, data.pending_approvals)" in fn("watchServerRun", "// ------------------------------------------------------------------ pedidos")  or "syncApprovals(view, data.pending_approvals)" in JS
    assert "stopPendingApprovals(view)" in fn("finishRun", "function handleEvent(")
    assert '"parado: nada foi feito"' in fn("stopPendingApprovals", "function syncApprovals(")
