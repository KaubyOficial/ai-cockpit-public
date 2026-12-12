"""Story 3.3 (integração) — o comando de verdade, sem leitor falso. Só com `COCKPIT_REAL=1`.
Abre o `app-server` do Codex (leitura de saldo, não gasta cota)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real
ROOT = Path(__file__).resolve().parent.parent


def run(*args):
    env = dict(os.environ, USERPROFILE=REAL_HOME, HOME=REAL_HOME, PYTHONIOENCODING="utf-8")
    env.pop("COCKPIT_DATA_DIR", None)
    env.pop("AI_FALLBACK_STATE_DIR", None)
    return subprocess.run([sys.executable, "-m", "cockpit", "status", *args], cwd=ROOT, env=env,
                          capture_output=True, timeout=120, check=False)


def test_status_real_json_uma_linha_por_backend_e_codex_medido():
    done = run("--json", "--refresh")
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    data = json.loads(done.stdout.decode("utf-8"))
    config = cfgmod.load_config()
    assert [e["id"] for e in data] == list(config["order"]) + [
        b for b in config["backends"] if b not in config["order"]]
    codex = next(e for e in data if e["id"] == "codex")
    assert codex["source"] == "medido" and codex["windows"]


def test_status_real_texto():
    done = run()
    assert done.returncode == 0
    assert "codex" in done.stdout.decode("utf-8")
