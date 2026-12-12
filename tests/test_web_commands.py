"""Story 9.5 (tela): a lista do "/" e os comandos do cockpit. O filtro e a decisão (web/commands.js) são testados
de verdade no node (tests/js/commands.test.js); aqui as garantias estáticas do app.js."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")


def fn(name, nxt):
    return JS[JS.index(f"function {name}("):JS.index(nxt)]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_filter_and_decision_unit_tests_pass_in_node():
    result = subprocess.run(["node", str(ROOT / "tests" / "js" / "commands.test.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    passed, total = re.search(r"(\d+)/(\d+) passaram", result.stdout).groups()
    assert passed == total and int(total) >= 10


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_commands_js_passes_node_check():
    assert subprocess.run(["node", "--check", str(WEB / "commands.js")], capture_output=True, timeout=60).returncode == 0


def test_commands_js_is_loaded_before_app_js_and_is_pure():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('src="commands.js"') < html.index('src="app.js"')
    text = (WEB / "commands.js").read_text(encoding="utf-8")
    for banned in ("document.", "innerHTML", "localStorage", "fetch(", "eval(", "http://", "https://"):
        assert banned not in text, banned


def test_list_has_sections_gray_items_and_no_item_limit():
    render = fn("renderSlash", "function completeSlash(")
    assert "slash-head" in render and "sectionLabel(section)" in render
    assert "slash-item" in render and '" off"' in render and "s.why" in render  # cinza + o motivo
    assert "SLASH_MAX_ITEMS" not in JS
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert ".slash-item.off" in css and ".slash-head" in css


def test_gray_or_unknown_command_sends_nothing():
    submit = fn("submitComposer", "function stopRun(")
    assert "window.CockpitCommands.decide(list, text)" in submit
    blocked = submit[submit.index('action.kind === "blocked"'):submit.index('action.kind === "local"')]
    assert "sendMessage" not in blocked and "return;" in blocked
    comp = fn("completeSlash", "// Teclas com a lista aberta")
    assert "!s.works" in comp and comp.index("!s.works") < comp.index("ta.value = head")  # cinza não completa


def test_cockpit_commands_run_in_the_page_or_on_the_server_without_calling_the_model():
    run = fn("runLocalCommand", "// ------------------------------------------------------------------ envio")
    for name in ('"usage"', '"cost"', '"context"', '"model"', '"clear"', '"compact"'):
        assert name in run, name
    assert "toggleCfg(view)" in run
    reset = fn("resetConversation", "async function runLocalCommand(")
    assert '"/api/chats/" + view.id + "/command"' in reset and "isBusy(view)" in reset
    assert "renderMessages(view)" in reset and "renderMemory(view)" in reset
    usage = fn("usageText", "// /clear e /compact")
    assert "usageSnapshot()" in usage and 'refreshStatus("claude")' in usage and "quotaRows()" in fn("usageSnapshot", "async function usageText(")  # o mesmo saldo do ◔
    assert "tokens" in fn("costText", "function contextText(") and "/ 4" in fn("contextText", "async function usageText(")


def test_quota_list_and_usage_share_the_same_rows():
    assert "quotaRows()" in fn("renderQuotaList", "function closeQuota(")


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_slash_cache_unit_tests_pass_in_node():
    result = subprocess.run(["node", str(ROOT / "tests" / "js" / "commands-cache.test.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    passed, total = re.search(r"(\d+)/(\d+)\s*$", result.stdout.strip()).groups()
    assert passed == total and int(total) >= 7


def test_slash_opens_from_the_cache_and_refreshes_in_the_background():
    update = fn("updateSlash", "function showSlash(")
    assert update.index("commandsCached(view)") < update.index("await commandsFor(view)")
    assert "showSlash(view, cached)" in update          # na hora, sem esperar o servidor
    assert "commandsFor(view).then(" in update          # atualiza em segundo plano
    assert "JSON.stringify(list) !== before" in update  # só refaz o menu aberto se a lista mudou
    assert "commandsRemember(view, list)" in fn("commandsFor", "function closeSlash(")
    assert "lsGet(COMMANDS_STORE_KEY)" in JS and "lsSet(COMMANDS_STORE_KEY" in JS  # localStorage via try/catch de lsGet/lsSet
