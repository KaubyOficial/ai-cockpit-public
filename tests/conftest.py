import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cockpit import keys, logsetup  # noqa: E402

# Home verdadeiro da máquina, guardado ANTES da fixture `isolated` trocá-lo: os testes
# `real` (assinatura de verdade) precisam do login do Claude Code em ~\.claude.
REAL_HOME = os.environ.get("USERPROFILE") or os.environ.get("HOME")
REAL_ENV = "COCKPIT_REAL"
# Pasta de dados do ai-memory verdadeira (token), guardada ANTES da fixture `isolated` trocá-la.
REAL_AI_MEMORY_DIR = os.environ.get("AI_MEMORY_DATA_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ai-memory")

ENV_KEYS = [
    "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY",
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "FOO_API_KEY", "COCKPIT_DATA_DIR",
]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """HOME e pasta de dados temporários; sem variáveis de chave; log fechado no fim."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COCKPIT_DATA_DIR", str(tmp_path / "data"))
    # Config = só o padrão do git (`backends.json` + `models.json`), nunca o `config/local.json` do
    # dono: o liga/desliga dele pela tela (ex.: Gemini desligado em 03/12) não pode mudar o resultado
    # de teste. Teste que precisa de um local.json próprio passa o seu `config_dir`.
    cfg_dir = tmp_path / "config-padrao"
    cfg_dir.mkdir()
    real_cfg = Path(__file__).resolve().parent.parent / "config"
    for name in ("backends.json", "models.json"):
        (cfg_dir / name).write_bytes((real_cfg / name).read_bytes())
    monkeypatch.setenv("COCKPIT_CONFIG_DIR", str(cfg_dir))
    # O ai-memory real nunca é tocado por teste comum: sem token, `memory.py` fica "desligada".
    monkeypatch.setenv("AI_MEMORY_DATA_DIR", str(tmp_path / "ai-memory-vazio"))
    keys._known.clear()
    yield
    logsetup.shutdown_logging()
    keys._known.clear()


@pytest.fixture(autouse=True)
def no_background_usage_read():
    """O `/api/status` dispara `claude -p "/usage"` quando a leitura está velha; teste comum nunca
    abre o `claude` de verdade (os testes da Story 10.6 ligam o leitor com um runner falso)."""
    from cockpit import quota_claude
    reader = quota_claude.usage_reader
    saved = (reader.enabled, reader.runner, reader.failure, reader.last_attempt, reader.last_info)
    reader.enabled = False
    reader.failure = reader.last_attempt = reader.last_info = None
    yield
    reader.wait(15)
    reader.enabled, reader.runner, reader.failure, reader.last_attempt, reader.last_info = saved


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", f"real: chamada de verdade à assinatura (gasta uso); só roda com {REAL_ENV}=1")


def pytest_collection_modifyitems(config, items):
    if os.environ.get(REAL_ENV) == "1":
        return
    skip = pytest.mark.skip(reason=f"chamada real à assinatura; rode com {REAL_ENV}=1")
    for item in items:
        if "real" in item.keywords:
            item.add_marker(skip)
