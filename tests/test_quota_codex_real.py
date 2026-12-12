"""Story 3.3 — leitura REAL do saldo do Codex (não gasta cota; só roda com COCKPIT_REAL=1).

Sobe o `codex app-server` de verdade, lê `account/rateLimits/read` e confere que nenhum
`codex.exe app-server` nosso ficou vivo (a linha de comando distingue do app desktop).
"""
import json
import subprocess
import time

import pytest

from cockpit import quota_codex
from conftest import REAL_HOME

pytestmark = pytest.mark.real


def appserver_pids():
    script = ("Get-CimInstance Win32_Process -Filter \"Name='codex.exe'\" | "
              "Where-Object { $_.CommandLine -match 'app-server' } | "
              "ForEach-Object { $_.ProcessId }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                         capture_output=True, text=True, timeout=60).stdout
    return {int(line) for line in out.split() if line.strip().isdigit()}


def test_real_read_is_measured_and_leaves_no_process(monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)  # o login do Codex é do home verdadeiro
    quota_codex.reset_cache()
    before = appserver_pids()
    out = quota_codex.read()
    print("\nCODEX LIDO:", json.dumps(out, ensure_ascii=False))
    assert out["id"] == "codex" and out["source"] == "medido", out
    assert out["windows"], "o login ChatGPT medido no spike deveria trazer ao menos uma janela"
    for win in out["windows"]:
        assert 0 <= win["used_pct"] <= 100 and win["resets_at"] > time.time() - 86400
    assert "accountId" not in json.dumps(out)
    deadline = time.monotonic() + 10
    leaked = appserver_pids() - before
    while leaked and time.monotonic() < deadline:
        time.sleep(0.5)
        leaked = appserver_pids() - before
    assert not leaked, f"codex.exe app-server nosso ficou vivo: {sorted(leaked)}"
    assert quota_codex.read() == out  # cache: não abre outro processo
    assert not (appserver_pids() - before)
