"""Story 3.3 — leitor do saldo do Codex, com `app-server` falso (tests/fake_codex_appserver.py)."""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from cockpit import procs, quota_codex

FAKE = str(Path(__file__).parent / "fake_codex_appserver.py")
EXE = [sys.executable, FAKE]
NOW = 1_794_000_000


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    quota_codex.reset_cache()
    monkeypatch.setenv("FAKE_APPSERVER_LOG", str(tmp_path / "launches.jsonl"))
    yield
    quota_codex.reset_cache()


def mode(monkeypatch, name):
    monkeypatch.setenv("FAKE_APPSERVER_MODE", name)


def launches(tmp_path):
    """{pid: métodos recebidos} de cada processo que o fake registrou."""
    path = tmp_path / "launches.jsonl"
    out = {}
    if path.exists():
        for line in path.read_bytes().decode().splitlines():
            row = json.loads(line)
            out[row["pid"]] = row["methods"]
    return out


def wait_dead(pid):
    deadline = time.monotonic() + 10
    while procs.is_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not procs.is_alive(pid)


def test_reads_the_measured_response(monkeypatch, tmp_path):
    mode(monkeypatch, "ok")
    out = quota_codex.read(now=NOW, exe=EXE)
    assert out == {
        "id": "codex", "state": "ok", "source": "medido", "read_at": NOW, "plan": "plus",
        "windows": [{"name": "5h", "used_pct": 1, "resets_at": 1794193169},
                    {"name": "7d", "used_pct": 73, "resets_at": 1794535597}],
        "used_pct": 73, "resets_at": 1794535597}
    text = json.dumps(out)
    assert "SEGREDO" not in text and "accountId" not in text
    (methods,) = launches(tmp_path).values()
    assert methods == ["initialize", "initialized", "account/rateLimits/read"]


def test_null_windows_are_not_shown_as_zero(monkeypatch):
    mode(monkeypatch, "nulls")
    out = quota_codex.read(now=NOW, exe=EXE)
    assert out["source"] == "medido" and out["windows"] == []
    assert "used_pct" not in out and "resets_at" not in out


def test_only_the_weekly_window(monkeypatch):
    mode(monkeypatch, "secondary")
    out = quota_codex.read(now=NOW, exe=EXE)
    assert [w["name"] for w in out["windows"]] == ["7d"]
    assert out["used_pct"] == 73


def test_reached_limit_is_cooldown(monkeypatch):
    mode(monkeypatch, "reached")
    out = quota_codex.read(now=NOW, exe=EXE)
    assert out["state"] == "cooldown" and out["used_pct"] == 100


def test_ordinary_usage_not_allowed_is_cooldown(monkeypatch):
    mode(monkeypatch, "notdone")
    assert quota_codex.read(now=NOW, exe=EXE)["state"] == "cooldown"


def test_unusual_window_length_gets_minutes_label():
    out = quota_codex.convert({"rateLimits": {"primary": {"usedPercent": 5, "windowDurationMins": 60,
                                                          "resetsAt": 9}}}, NOW)
    assert out["windows"][0]["name"] == "60min"


def test_notifications_and_noise_between_answers_are_ignored(monkeypatch):
    mode(monkeypatch, "notif")
    out = quota_codex.read(now=NOW, exe=EXE)
    assert out["source"] == "medido" and out["used_pct"] == 73


@pytest.mark.parametrize("name", ["rpcerror", "badshape", "initfail"])
def test_failures_become_unknown_without_numbers(monkeypatch, name):
    mode(monkeypatch, name)
    out = quota_codex.read(now=NOW, exe=EXE)
    assert out["id"] == "codex" and out["state"] == "ok" and out["source"] == "desconhecido"
    assert out["read_at"] == NOW and out["note"].startswith("desconhecido")
    assert "used_pct" not in out and "windows" not in out
    assert "Users" not in out["note"]


def test_missing_executable_is_unknown(tmp_path):
    out = quota_codex.read(now=NOW, exe=[str(tmp_path / "nao-existe.exe")])
    assert out["source"] == "desconhecido" and "abrir" in out["note"]


def test_exe_not_found_by_discovery(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_FALLBACK_CODEX_EXE", str(tmp_path / "nada.exe"))
    out = quota_codex.read(now=NOW)
    assert out["source"] == "desconhecido" and "não encontrado" in out["note"]


def test_timeout_is_unknown_and_leaves_no_orphan(monkeypatch, tmp_path):
    mode(monkeypatch, "hang")
    started = time.monotonic()
    out = quota_codex.read(now=NOW, exe=EXE, timeout=1.5)
    assert out["source"] == "desconhecido" and "a tempo" in out["note"]
    assert time.monotonic() - started < 15
    (pid,) = launches(tmp_path)
    assert wait_dead(pid), "o app-server falso ficou vivo depois do prazo"


def test_clean_exit_after_a_good_read(monkeypatch, tmp_path):
    mode(monkeypatch, "ok")
    quota_codex.read(now=NOW, exe=EXE)
    (pid,) = launches(tmp_path)
    assert wait_dead(pid)


def test_cache_for_sixty_seconds(monkeypatch, tmp_path):
    mode(monkeypatch, "ok")
    first = quota_codex.read(now=NOW, exe=EXE)
    again = quota_codex.read(now=NOW + 59, exe=EXE)
    assert len(launches(tmp_path)) == 1
    assert again == first and again is not first
    again["windows"].clear()  # mexer na cópia não estraga o cache
    assert quota_codex.read(now=NOW + 59, exe=EXE) == first
    later = quota_codex.read(now=NOW + 60, exe=EXE)
    assert len(launches(tmp_path)) == 2
    assert later["read_at"] == NOW + 60


def test_failure_is_cached_too(monkeypatch, tmp_path):
    mode(monkeypatch, "rpcerror")
    quota_codex.read(now=NOW, exe=EXE)
    quota_codex.read(now=NOW + 10, exe=EXE)
    assert len(launches(tmp_path)) == 1


def test_two_simultaneous_reads_open_one_process(monkeypatch, tmp_path):
    mode(monkeypatch, "ok")
    monkeypatch.setenv("FAKE_APPSERVER_START_DELAY", "0.5")  # segura o 1o para o 2o chegar junto
    results = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait()
        results.append(quota_codex.read(now=NOW, exe=EXE))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(results) == 2 and results[0] == results[1]
    assert len(launches(tmp_path)) == 1


def test_module_never_sends_the_credit_consuming_method():
    source = Path(quota_codex.__file__).read_bytes().decode()
    assert '"account/rateLimitResetCredit/consume"' not in source  # só aparece citado na docstring, sem aspas
    assert '"method": "account/rateLimits/read"' in source
