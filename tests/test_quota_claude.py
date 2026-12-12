"""Story 3.2 — saldo da assinatura Claude a partir do `rate_limit_event` (plano A do spike 0.1)."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

from cockpit import cli_backends, fcc, procs, quota_claude
from cockpit import config as cfgmod

FAKE = str(Path(__file__).resolve().parent / "fake_claude.py")

# Evento literal medido no spike 0.1 (§2.4): seven_day, utilization 0.04 = 4 %.
MEASURED = ('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","resetsAt":1794697200,'
            '"rateLimitType":"seven_day","overageStatus":"rejected","overageDisabledReason":"out_of_credits",'
            '"isUsingOverage":false,"unifiedWindows":{"seven_day":{"utilization":0.04,"resetsAt":1794697200,'
            '"status":"allowed"}}},"uuid":"00000000-0000-4000-8000-000000000001",'
            '"session_id":"00000000-0000-4000-8000-000000000002"}')
INFO = json.loads(MEASURED)["rate_limit_info"]
NOW = 1794600000  # antes do resetsAt medido


def stored(path, **over):
    rec = quota_claude.build_record(INFO, NOW)
    rec.update(over)
    path.write_bytes(json.dumps(rec).encode())
    return rec


def test_measured_example_is_4_percent_not_400(tmp_path):
    path = tmp_path / "r.json"
    stored(path)
    out = quota_claude.read(now=NOW + 60, path=path)
    assert out["id"] == "claude_code" and out["source"] == "medido" and out["state"] == "ok"
    assert out["windows"] == [{"name": "7d", "used_pct": 4.0, "resets_at": 1794697200}]
    assert out["used_pct"] == 4.0 and out["resets_at"] == 1794697200 and out["read_at"] == NOW


def test_fraction_is_multiplied_by_100_and_rounded(tmp_path):
    path = tmp_path / "r.json"
    stored(path, windows={"five_hour": {"utilization": 0.123456, "resetsAt": NOW + 100, "status": "allowed"},
                          "seven_day": {"utilization": 0.12, "resetsAt": NOW + 200, "status": "allowed"}})
    out = quota_claude.read(now=NOW, path=path)
    by = {w["name"]: w["used_pct"] for w in out["windows"]}
    assert by == {"5h": 12.3, "7d": 12.0}
    assert out["used_pct"] == 12.3 and out["resets_at"] == NOW + 100  # a janela de maior uso


def test_unknown_window_name_is_kept_raw_and_absent_is_not_zero(tmp_path):
    path = tmp_path / "r.json"
    stored(path, windows={"seven_day_opus": {"utilization": 0.5, "resetsAt": NOW + 5, "status": "allowed"}})
    out = quota_claude.read(now=NOW, path=path)
    assert [w["name"] for w in out["windows"]] == ["seven_day_opus"]


def test_no_file_is_unknown_without_numbers(tmp_path):
    out = quota_claude.read(now=NOW, path=tmp_path / "nao-existe.json")
    assert out["source"] == "desconhecido" and out["note"] == (
        "desconhecido (nenhuma leitura ainda — abra um chat com Claude Code)")
    assert "used_pct" not in out and "windows" not in out and out["read_at"] is None


def test_corrupt_file_is_unknown(tmp_path):
    path = tmp_path / "r.json"
    path.write_bytes(b"{nao e json")
    assert quota_claude.read(now=NOW, path=path)["source"] == "desconhecido"
    path.write_bytes(b"[1, 2]")
    assert quota_claude.read(now=NOW, path=path)["source"] == "desconhecido"


def test_stale_reading_keeps_numbers_marked_unknown_with_local_time(tmp_path):
    path = tmp_path / "r.json"
    stored(path)
    later = NOW + quota_claude.FRESH_SECONDS + 1
    out = quota_claude.read(now=later, path=path)
    assert out["source"] == "desconhecido" and out["used_pct"] == 4.0
    hhmm = time.strftime("%H:%M", time.localtime(NOW))
    assert out["note"] == f"desconhecido (última leitura {hhmm})"
    fresh = quota_claude.read(now=NOW + quota_claude.FRESH_SECONDS, path=path)
    assert fresh["source"] == "medido" and "note" not in fresh


def test_window_past_its_reset_is_dropped(tmp_path):
    path = tmp_path / "r.json"
    stored(path, windows={"five_hour": {"utilization": 0.9, "resetsAt": NOW - 1, "status": "allowed"},
                          "seven_day": {"utilization": 0.1, "resetsAt": NOW + 9, "status": "allowed"}})
    out = quota_claude.read(now=NOW, path=path)
    assert [w["name"] for w in out["windows"]] == ["7d"] and out["used_pct"] == 10.0


def test_rejected_before_reset_is_cooldown_and_after_is_ok(tmp_path):
    path = tmp_path / "r.json"
    stored(path, status="rejected", resetsAt=NOW + 3600, windows={})
    out = quota_claude.read(now=NOW, path=path)
    assert out["state"] == "cooldown" and out["resets_at"] == NOW + 3600
    assert quota_claude.read(now=NOW + 3601, path=path)["state"] == "ok"


def test_recorder_writes_atomically_and_merges_windows_of_the_stream(tmp_path):
    path = tmp_path / "sub" / "r.json"
    rec = quota_claude.Recorder(path=path, clock=lambda: NOW)
    rec.feed({"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.2, "resetsAt": NOW + 9}}})
    rec.feed(INFO)
    data = json.loads(path.read_bytes().decode("utf-8"))
    assert data["read_at"] == NOW and data["rateLimitType"] == "seven_day" and data["status"] == "allowed"
    assert set(data["windows"]) == {"five_hour", "seven_day"}
    assert data["windows"]["seven_day"] == {"utilization": 0.04, "resetsAt": 1794697200, "status": "allowed"}
    assert [p.name for p in path.parent.iterdir()] == ["r.json"]  # sem sobra de .tmp
    rec.feed("lixo")  # não levanta


def test_write_failure_is_a_warning_not_an_exception(tmp_path):
    blocker = tmp_path / "arquivo"
    blocker.write_bytes(b"x")
    assert quota_claude.write_record({"read_at": 1}, path=blocker / "r.json") is False


# ---------------------------------------------------------------- ligação com o backend

@pytest.fixture
def backend_world(tmp_path, monkeypatch):
    state = tmp_path / "fake-state"
    state.mkdir()
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(state))
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "projeto"
    project.mkdir()
    yield project
    procs.kill_all()
    assert procs.running() == []


def chat_of(project):
    return {"id": "c1", "project_dir": str(project), "mode": "read", "cli_session": {}}


def test_subscription_backend_records_the_event(backend_world, monkeypatch):
    cfg = dict(cfgmod.load_config()["backends"]["claude_code"])
    backend = cli_backends.make("claude_code", cfg)
    monkeypatch.setattr(backend, "executable", lambda: [sys.executable, FAKE])
    events = list(backend.send(chat_of(backend_world), "oi #measured"))
    assert events[-1]["type"] == "done"
    path = quota_claude.file_path()
    assert path.is_file()
    data = json.loads(path.read_bytes().decode("utf-8"))
    assert data["windows"]["seven_day"]["utilization"] == 0.04
    out = quota_claude.read(path=path, now=data["read_at"] + 1)
    assert out["source"] == "medido" and out["windows"][0]["used_pct"] == 4.0


def test_fcc_backend_never_writes_the_file(backend_world, monkeypatch):
    cfg = dict(cfgmod.load_config()["backends"]["claude_code_fcc"])
    backend = cli_backends.make("claude_code_fcc", cfg)
    monkeypatch.setattr(backend, "executable", lambda: [sys.executable, FAKE])
    monkeypatch.setattr(fcc, "healthy", lambda *a, **k: True)
    events = list(backend.send(chat_of(backend_world), "oi #measured"))
    assert events[-1]["type"] == "done"
    assert not quota_claude.file_path().exists()


def test_write_failure_does_not_break_the_chat(backend_world, monkeypatch):
    cfg = dict(cfgmod.load_config()["backends"]["claude_code"])
    backend = cli_backends.make("claude_code", cfg)
    monkeypatch.setattr(backend, "executable", lambda: [sys.executable, FAKE])

    def boom(*a, **k):
        raise OSError("disco cheio")
    monkeypatch.setattr(os, "replace", boom)
    events = list(backend.send(chat_of(backend_world), "oi #measured"))
    assert events[-1]["type"] == "done"
    assert not quota_claude.file_path().exists()
