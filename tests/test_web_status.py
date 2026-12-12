"""Story 9.4 (tela): aviso de "rodando". Os textos e o tempo (web/status.js) são testados no node
(tests/js/status.test.js); aqui as garantias estáticas do app.js. O passo a passo com SSE falso no Edge está no relatório."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")


def fn(name, nxt):
    return JS[JS.index(f"function {name}("):JS.index(nxt)]


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_status_text_unit_tests_pass_in_node():
    result = subprocess.run(["node", str(ROOT / "tests" / "js" / "status.test.js")], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    passed, total = re.search(r"(\d+)/(\d+) passaram", result.stdout).groups()
    assert passed == total and int(total) >= 8
    assert subprocess.run(["node", "--check", str(WEB / "status.js")], capture_output=True, timeout=60).returncode == 0


def test_status_js_is_loaded_before_app_js_and_is_pure():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('src="status.js"') < html.index('src="app.js"')
    text = (WEB / "status.js").read_text(encoding="utf-8")
    for banned in ("document.", "innerHTML", "localStorage", "fetch(", "eval(", "http://", "https://"):
        assert banned not in text, banned


def test_status_event_shows_a_line_with_spinner_and_timer_that_ticks_every_second():
    handle = JS[JS.index('case "status":'):JS.index('case "delta":')]
    assert "setStatus(view, ev)" in handle
    assert "statusLine(st, Date.now() / 1000)" in fn("renderStatus", "function setStatus(")
    assert "setInterval(" in fn("startStatusTicker", "// ---- \"terminou")  and "1000" in fn("startStatusTicker", "// ---- \"terminou")
    assert "status-spin" in fn("setStatus", "function hideStatus(") and ".status-spin" in CSS and "turn" in CSS
    # a linha fica por último e some quando o texto chega
    assert "hideStatus(view)" in JS[JS.index('case "delta":'):][:200]
    assert "placeStatus(view);\n}" in JS[JS.index("function handleEvent("):JS.index("function handleTool(")]


def test_total_time_is_shown_on_the_answer_and_after_reload():
    done = JS[JS.index('case "done":'):JS.index('case "error":')]
    assert "ev.elapsed_ms" in done and "fmtElapsed" in done
    assert "msg.elapsed_ms" in fn("metaFor", "function eventText(")


def test_stop_shows_parado_then_clears_and_finish_removes_the_line():
    stop = fn("stopRun", "function parseSseBlock(")
    assert 'phase: "parado"' in stop and stop.index('phase: "parado"') < stop.index("view.ctl.abort()")
    finish = fn("finishRun", "function handleEvent(")
    assert "STOPPED_SHOW_MS" in finish and "clearStatus(view)" in finish


def test_running_dot_on_tab_and_config_line_and_page_reload_watch():
    assert 'isBusy(view) ? " on" : ""' in fn("renderTabs", "function renderAllTabs(")
    assert '"running", isBusy(view)' in fn("renderCfgLine", "function closeCfg(") and ".cfg-line.running::before" in CSS
    assert "chat.running === true" in fn("createView", "function renderControls(")
    watch = fn("watchServerRun", "// ------------------------------------------------------------------ envio")
    assert "chat.running_since" in watch and "3000" in watch and "data.running !== true" in watch
    assert "isBusy(view)" in fn("renderControls", "function renderBackends(")  # enviar fica travado enquanto roda no servidor


def test_finished_in_another_tab_stays_marked_until_viewed_and_survives_reload_in_local_storage():
    assert 'LS_SEEN = "aicockpit.seen.v1"' in JS
    seen = fn("markSeen", "// Ao abrir a página")
    assert "lsSet(LS_SEEN" in seen and "lsGet(LS_SEEN" in fn("loadSeen", "function markSeen(")  # helpers com try/catch
    init = fn("initUnread", "// Página recarregada")
    assert "Date.parse(view.chat.updated" in init and 'view.unread = "done"' in init
    assert "markSeen(view.id)" in fn("setActive", "function adoptActive(")
    assert "initUnread(" in JS[JS.index("async function restoreLayout("):]


# ---------------------------------------------------------------- Story 10.6 (tela)

def test_quota_popover_and_usage_ask_for_the_claude_reading_and_poll_while_reading():
    assert '"/api/status" + (asked ? "?refresh=claude" : "")' in fn("refreshStatus", "// Enquanto o /usage do Claude roda")
    assert 'refreshStatus("claude")' in fn("toggleQuota", "async function refreshMemoryGlobal(")
    assert 'refreshStatus("claude")' in fn("usageText", "// A resposta do /usage")
    poll = fn("scheduleReadingPoll", "// Hora de renovação")
    assert "Usage.anyReading(state.statusById)" in poll and "Usage.FAST_POLL_MS" in poll and "Usage.FAST_POLL_MAX_MS" in poll
    assert "paintUsageReply();" in fn("refreshStatus", "// Enquanto o /usage do Claude roda")  # a resposta do chat se atualiza


def test_usage_text_is_dom_text_and_raw_goes_in_a_pre_as_text():
    paint = fn("paintUsageReply", "async function showUsageReply(")
    assert "body.textContent" in paint and 'el("pre", { class: "usage-raw", text: snap.raw })' in paint
    assert "innerHTML" not in paint and "innerHTML" not in fn("quotaRows", "function renderQuotaList(")
    assert "Usage.subLines(entry)" in fn("quotaRows", "function renderQuotaList(") and "quota-sub" in fn("renderQuotaList", "function closeQuota(")
    assert ".usage-raw" in CSS and ".quota-sub" in CSS


def test_usage_js_is_loaded_before_app_js_and_is_pure():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert html.index('src="usage.js"') < html.index('src="app.js"')
    text = (WEB / "usage.js").read_text(encoding="utf-8")
    for banned in ("document.", "innerHTML", "localStorage", "fetch(", "eval(", "http://", "https://"):
        assert banned not in text, banned


@pytest.mark.skipif(shutil.which("node") is None, reason="node não está no PATH")
def test_usage_and_tab_menu_unit_tests_pass_in_node():
    for name in ("usage.test.js", "tab-menu.test.js"):
        result = subprocess.run(["node", str(ROOT / "tests" / "js" / name)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
