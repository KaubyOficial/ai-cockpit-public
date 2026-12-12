"""Story 10.6 — `/usage` e ◔ com a cota do Claude de verdade (`claude -p "/usage"`, decisão 5.4)."""
import http.client
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cockpit import cli_backends, logsetup, quota, quota_claude, server
from cockpit import config as cfgmod

FIXTURE = json.loads((Path(__file__).resolve().parent / "usage_spike09.json").read_bytes().decode("utf-8"))
SP = ZoneInfo("America/Sao_Paulo")
NOW = datetime(2026, 11, 12, 0, 12, tzinfo=SP).timestamp()  # a hora da leitura gravada
NOV14_8PM = int(datetime(2026, 11, 14, 20, 0, tzinfo=SP).timestamp())
PORT = 5473


def week(pct, extra=""):
    return f"Current week (all models): {pct}% used · resets Nov 14, 8pm (America/Sao_Paulo){extra}"


def envelope(text, cost=0, turns=0, **over):
    data = {"type": "result", "subtype": "success", "is_error": False, "num_turns": turns,
            "total_cost_usd": cost, "duration_ms": 9000, "result": text}
    data.update(over)
    return json.dumps(data)


# ---------------------------------------------------------------- parser

def test_recorded_spike_output_gives_week_and_model_week():
    rec = quota_claude.parse_usage(FIXTURE["result"], NOW)
    week_win = rec["windows"]["seven_day"]
    assert week_win["resetsAt"] == NOV14_8PM
    assert 0 < week_win["utilization"] < 1 and week_win["status"] == "allowed"
    assert "five_hour" not in rec["windows"]  # sem janela de 5 h no texto = não aparece (nunca vira 0 %)
    assert rec["windows"]["seven_day_fable"]["resetsAt"] == NOV14_8PM
    assert rec["source"] == "usage" and rec["status"] == "allowed" and rec["rateLimitType"] == "seven_day"
    assert rec["resetsAt"] == NOV14_8PM and rec["read_at"] == int(NOW)


def test_spike_09_sample_36_percent():
    text = ("You are currently using your subscription to power your Claude Code usage\n\n"
            + week(36) + "\n\nWhat's contributing to your usage?")
    rec = quota_claude.parse_usage(text, NOW)
    assert rec["windows"] == {"seven_day": {"utilization": 0.36, "resetsAt": NOV14_8PM, "status": "allowed"}}


def test_fraction_unit_matches_the_stream_writer(tmp_path):
    path = tmp_path / "r.json"
    quota_claude.write_record(quota_claude.parse_usage(week(36), NOW), path)
    out = quota_claude.read(now=NOW + 60, path=path)
    assert out["windows"] == [{"name": "7d", "used_pct": 36.0, "resets_at": NOV14_8PM}]
    assert out["used_pct"] == 36.0 and out["source"] == "medido"


@pytest.mark.parametrize("session_line", [
    "Current session: 12% used · resets 3pm (America/Sao_Paulo)",
    "Current session (5 hours): 12% used · resets 3:00pm (America/Sao_Paulo)",
    "Current 5-hour window: 12% used · resets 3pm (America/Sao_Paulo)",
])
def test_with_five_hour_window(session_line):
    rec = quota_claude.parse_usage(session_line + "\n" + week(40), NOW)
    five = rec["windows"]["five_hour"]
    assert five["utilization"] == 0.12
    assert five["resetsAt"] == int(datetime(2026, 11, 12, 15, 0, tzinfo=SP).timestamp())
    assert rec["windows"]["seven_day"]["utilization"] == 0.4


def test_time_only_reset_rolls_to_tomorrow_when_already_past():
    rec = quota_claude.parse_usage("Current session: 5% used · resets 12am (America/Sao_Paulo)", NOW)
    assert rec["windows"]["five_hour"]["resetsAt"] == int(datetime(2026, 11, 13, 0, 0, tzinfo=SP).timestamp())


def test_date_without_year_rolls_to_next_year():
    dec = datetime(2026, 12, 30, 12, 0, tzinfo=SP).timestamp()
    rec = quota_claude.parse_usage("Current week (all models): 9% used · resets Jan 2, 8am (America/Sao_Paulo)", dec)
    assert rec["windows"]["seven_day"]["resetsAt"] == int(datetime(2027, 1, 2, 8, 0, tzinfo=SP).timestamp())


def test_unparseable_reset_time_keeps_percent_with_null_reset():
    rec = quota_claude.parse_usage("Current week (all models): 9% used · resets whenever", NOW)
    assert rec["windows"]["seven_day"] == {"utilization": 0.09, "resetsAt": None, "status": "allowed"}


def test_decimal_and_full_window():
    rec = quota_claude.parse_usage("Current week (all models): 100% used · resets Nov 14, 8pm (America/Sao_Paulo)", NOW)
    assert rec["status"] == "rejected" and rec["windows"]["seven_day"]["utilization"] == 1.0
    assert quota_claude.parse_usage("Current session: 12,5% used", NOW)["windows"]["five_hour"]["utilization"] == 0.125


@pytest.mark.parametrize("text", [
    "You've hit your limit · resets Nov 14, 8pm (America/Sao_Paulo)",
    "Usage limit reached · resets Nov 14, 8pm (America/Sao_Paulo)",
    "You have reached your weekly limit. Limit resets Nov 14, 8pm (America/Sao_Paulo)",
])
def test_limit_reached_is_rejected_with_the_return_time(text, tmp_path):
    rec = quota_claude.parse_usage(text, NOW)
    assert rec["status"] == "rejected" and rec["resetsAt"] == NOV14_8PM and rec["windows"] == {}
    path = tmp_path / "r.json"
    quota_claude.write_record(rec, path)
    out = quota_claude.read(now=NOW + 5, path=path)
    assert out["state"] == "cooldown" and out["resets_at"] == NOV14_8PM
    assert "used_pct" not in out  # sem janela não há número


def test_limit_reached_beside_windows_keeps_them():
    rec = quota_claude.parse_usage("You've hit your limit · resets 3pm (America/Sao_Paulo)\n" + week(100), NOW)
    assert rec["status"] == "rejected" and rec["resetsAt"] == int(datetime(2026, 11, 12, 15, 0, tzinfo=SP).timestamp())
    assert rec["windows"]["seven_day"]["utilization"] == 1.0


@pytest.mark.parametrize("text", [
    "", "Something else entirely", "Usage: /usage", "Current week (all models): lots used",
    "You've hit your limit", "Current week (all models): 450% used"])
def test_unknown_text_raises_never_guesses(text):
    with pytest.raises(quota_claude.UsageUnknown):
        quota_claude.parse_usage(text, NOW)


# ---------------------------------------------------------------- saída JSON do claude

def test_interpret_output_ok_has_cost_zero():
    rec, info = quota_claude.interpret_output(envelope(week(44)), NOW)
    assert rec["windows"]["seven_day"]["utilization"] == 0.44
    assert info == {"cost_usd": 0, "duration_ms": 9000}


def test_interpret_output_rejects_a_reading_that_reached_the_model():
    with pytest.raises(quota_claude.UsageUnknown) as caught:
        quota_claude.interpret_output(envelope(week(44), cost=0.1014, turns=1), NOW)
    assert "chegou ao modelo" in str(caught.value) and caught.value.raw
    with pytest.raises(quota_claude.UsageUnknown, match="chegou ao modelo"):
        quota_claude.interpret_output(envelope(week(44), turns=1), NOW)


def test_interpret_output_garbage_and_errors_keep_the_raw_text():
    with pytest.raises(quota_claude.UsageUnknown) as caught:
        quota_claude.interpret_output("nao e json", NOW)
    assert caught.value.raw == "nao e json"
    with pytest.raises(quota_claude.UsageUnknown, match="erro"):
        quota_claude.interpret_output(envelope("boom", is_error=True), NOW)
    with pytest.raises(quota_claude.UsageUnknown) as caught:
        quota_claude.interpret_output(envelope("Texto novo do Claude Code"), NOW)
    assert "desconhecido" in str(caught.value) and caught.value.raw == "Texto novo do Claude Code"


def test_command_has_no_mcp_no_hooks_no_session_and_prompt_goes_by_stdin():
    cmd = quota_claude.usage_command(["claude"])
    assert cmd[:2] == ["claude", "-p"] and "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert json.loads(cmd[cmd.index("--settings") + 1]) == {"disableAllHooks": True}
    assert cmd[cmd.index("--output-format") + 1] == "json" and "/usage" not in cmd


# ---------------------------------------------------------------- agendamento (uma leitura por vez, 15 min)

class StubBackend:
    enabled = True

    def __init__(self, exe=("claude",)):
        self.exe = list(exe) if exe else None

    def executable(self):
        return self.exe

    def environment(self):
        return {"X": "1"}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = Clock(NOW)
    calls = []
    gate = threading.Event()
    gate.set()
    state = {"out": envelope(week(44)), "rc": 0, "raise": None}

    def runner(cmd, env, cwd, timeout):
        calls.append((cmd, env, cwd, timeout))
        gate.wait(10)
        if state["raise"]:
            raise state["raise"]
        return state["rc"], state["out"], "stderr text"

    reader = quota_claude.UsageReader(runner=runner, clock=clock)
    monkeypatch.setattr(quota_claude, "usage_reader", reader)  # `read()` enxerga este leitor
    path = tmp_path / "data" / "claude-rate-limits.json"
    return type("W", (), {"reader": reader, "clock": clock, "calls": calls, "gate": gate, "state": state,
                          "path": path, "backend": StubBackend()})()


def test_stale_triggers_one_background_read_and_writes_source_usage(world):
    assert world.reader.maybe_refresh(world.backend, path=world.path) is True
    assert world.reader.wait(10)
    assert len(world.calls) == 1
    cmd, env, cwd, timeout = world.calls[0]
    assert cmd == quota_claude.usage_command(["claude"]) and env == {"X": "1"} and cwd == world.path.parent
    raw = json.loads(world.path.read_bytes().decode("utf-8"))
    assert raw["source"] == "usage" and raw["windows"]["seven_day"]["utilization"] == 0.44
    assert world.reader.failure is None and world.reader.last_info["cost_usd"] == 0
    out = quota_claude.read(now=NOW + 30, path=world.path)
    assert out["read_source"] == "usage" and out["reading"] is False and "error" not in out


def test_never_two_at_once_and_reading_flag_is_visible(world):
    world.gate.clear()
    assert world.reader.maybe_refresh(world.backend, path=world.path) is True
    assert world.reader.reading is True
    world.clock.now += 3600
    assert world.reader.maybe_refresh(world.backend, path=world.path) is False
    assert world.reader.maybe_refresh(world.backend, explicit=True, path=world.path) is False
    during = quota_claude.read(now=NOW, path=world.path)
    assert during["reading"] is True and during["source"] == "desconhecido"
    world.gate.set()
    assert world.reader.wait(10) and len(world.calls) == 1
    assert quota_claude.read(now=world.clock.now, path=world.path)["reading"] is False


def test_fresh_reading_does_not_trigger_and_16_minutes_does(world):
    quota_claude.write_record(quota_claude.parse_usage(week(10), NOW), world.path)
    world.clock.now = NOW + quota_claude.FRESH_SECONDS
    assert world.reader.maybe_refresh(world.backend, path=world.path) is False
    world.clock.now = NOW + quota_claude.FRESH_SECONDS + 1
    assert world.reader.maybe_refresh(world.backend, path=world.path) is True
    assert world.reader.wait(10)


def test_after_a_read_the_next_one_waits_for_the_15_minutes(world):
    assert world.reader.maybe_refresh(world.backend, path=world.path) and world.reader.wait(10)
    world.clock.now += 600
    assert world.reader.maybe_refresh(world.backend, path=world.path) is False
    world.clock.now += 400  # 1000 s > 15 min: a leitura gravada está velha
    assert world.reader.maybe_refresh(world.backend, path=world.path) is True
    assert world.reader.wait(10) and len(world.calls) == 2


def test_failure_shows_unknown_with_reason_and_raw_and_backs_off(world):
    world.state["out"] = envelope("Texto novo do Claude Code")
    assert world.reader.maybe_refresh(world.backend, path=world.path) and world.reader.wait(10)
    assert not world.path.exists()  # nada é gravado
    out = quota_claude.read(now=NOW + 5, path=world.path)
    assert out["source"] == "desconhecido" and out["note"].startswith("desconhecido (formato do /usage desconhecido")
    assert out["error"].startswith("formato do /usage desconhecido") and out["raw"] == "Texto novo do Claude Code"
    assert "used_pct" not in out
    world.clock.now += 200  # recuo de 5 min vale para o poll, não para o pedido do usuário
    assert world.reader.maybe_refresh(world.backend, path=world.path) is False
    world.clock.now += 5
    assert world.reader.maybe_refresh(world.backend, explicit=True, path=world.path) is True
    assert world.reader.wait(10)
    world.clock.now += 30
    assert world.reader.maybe_refresh(world.backend, explicit=True, path=world.path) is False  # 60 s mínimo
    world.clock.now += 400  # passou o recuo de 5 min
    world.state["out"] = envelope(week(50))
    assert world.reader.maybe_refresh(world.backend, path=world.path) is True and world.reader.wait(10)
    assert world.reader.failure is None
    assert "error" not in quota_claude.read(now=world.clock.now, path=world.path)


def test_stale_numbers_stay_marked_unknown_when_the_new_read_fails(world):
    quota_claude.write_record(quota_claude.parse_usage(week(36), NOW), world.path)
    world.clock.now = NOW + 3600
    world.state["rc"] = 1
    assert world.reader.maybe_refresh(world.backend, path=world.path) and world.reader.wait(10)
    out = quota_claude.read(now=world.clock.now, path=world.path)
    assert out["source"] == "desconhecido" and out["used_pct"] == 36.0
    assert out["error"] == "claude saiu com código 1" and out["raw"] == "stderr text"


def test_timeout_and_crash_become_reasons_not_exceptions(world):
    world.state["raise"] = TimeoutError("x")
    assert world.reader.maybe_refresh(world.backend, path=world.path) and world.reader.wait(10)
    assert "passou de 60s" in world.reader.failure["reason"]
    world.clock.now += 400
    world.state["raise"] = OSError("sem processo")
    assert world.reader.maybe_refresh(world.backend, path=world.path) and world.reader.wait(10)
    assert world.reader.failure["reason"] == "leitura do /usage falhou (OSError)"
    assert world.reader.reading is False


def test_disabled_missing_exe_or_off_backend_never_run(world):
    world.reader.enabled = False
    assert world.reader.maybe_refresh(world.backend, path=world.path) is False
    world.reader.enabled = True
    assert world.reader.maybe_refresh(StubBackend(exe=None), path=world.path) is False
    off = StubBackend()
    off.enabled = False
    assert world.reader.maybe_refresh(off, path=world.path) is False
    assert world.reader.maybe_refresh(None, path=world.path) is False
    assert world.calls == [] and world.reader.runs == 0


def test_stream_writes_source_stream_and_newest_wins(world):
    world.reader.maybe_refresh(world.backend, path=world.path)
    world.reader.wait(10)
    rec = quota_claude.Recorder(path=world.path, clock=lambda: NOW + 90)
    rec.feed({"status": "allowed", "rateLimitType": "seven_day", "resetsAt": NOV14_8PM,
              "unifiedWindows": {"seven_day": {"utilization": 0.46, "resetsAt": NOV14_8PM, "status": "allowed"}}})
    raw = json.loads(world.path.read_bytes().decode("utf-8"))
    assert raw["source"] == "stream"
    out = quota_claude.read(now=NOW + 100, path=world.path)
    assert out["read_source"] == "stream" and out["used_pct"] == 46.0
    assert out["read_label"] == "lido do stream " + time.strftime("%H:%M", time.localtime(NOW + 90))


def test_old_file_without_source_is_labelled_stream(tmp_path):
    path = tmp_path / "r.json"
    path.write_bytes(json.dumps({"read_at": NOW, "status": "allowed", "windows": {}}).encode())
    assert quota_claude.read(now=NOW, path=path)["read_source"] == "stream"


def test_read_label_says_where_and_when(world):
    world.reader.maybe_refresh(world.backend, path=world.path)
    world.reader.wait(10)
    out = quota_claude.read(now=NOW + 5, path=world.path)
    assert out["read_label"] == "lido do /usage " + time.strftime("%H:%M", time.localtime(int(NOW)))


def test_format_table_shows_reading_and_label():
    entry = {"id": "claude_code", "state": "ok", "source": "desconhecido", "read_at": NOW, "windows": [],
             "reading": True, "read_label": "lido do /usage 00:12", "note": "desconhecido (última leitura 00:12)"}
    line = quota.format_table([entry]).splitlines()[-1]
    assert "lendo…" in line and "lido do /usage 00:12" in line


# ---------------------------------------------------------------- /api/status dispara a leitura

def _get(path):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


@pytest.fixture
def live(world, tmp_path, monkeypatch):
    monkeypatch.setattr(quota_claude, "file_path", lambda: world.path)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    backend = cli_backends.make("claude_code", dict(cfg["backends"]["claude_code"]))
    backend.executable = lambda: ["claude"]
    logsetup.setup_logging()
    httpd = server.make_server(PORT, config={"order": ["claude_code"], "backends": cfg["backends"]},
                               backends={"claude_code": backend}, web_dir=tmp_path)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def test_api_status_with_stale_reading_starts_the_read_and_answers_reading_true(live, world):
    world.clock.now = time.time()
    world.gate.clear()
    status, body = _get("/api/status")
    claude = {e["id"]: e for e in body["backends"]}["claude_code"]
    assert status == 200 and claude["reading"] is True and claude["source"] == "desconhecido"
    world.gate.set()
    assert world.reader.wait(10)
    status, body = _get("/api/status")  # leitura fresca: não dispara de novo
    claude = body["backends"][0]
    assert claude["source"] == "medido" and claude["read_source"] == "usage" and claude["reading"] is False
    assert claude["windows"][0]["name"] == "7d" and claude["read_label"].startswith("lido do /usage ")
    assert len(world.calls) == 1


def test_api_status_refresh_claude_bypasses_failure_backoff_only(live, world):
    world.clock.now = time.time()
    world.state["rc"] = 1
    _get("/api/status")
    assert world.reader.wait(10) and world.reader.failure
    world.clock.now += 120
    _get("/api/status")  # poll comum: dentro do recuo de 5 min
    assert world.reader.wait(10) and len(world.calls) == 1
    world.state["rc"] = 0
    status, body = _get("/api/status?refresh=claude")  # pedido do usuário: relança
    assert world.reader.wait(10) and len(world.calls) == 2
    assert world.reader.failure is None
