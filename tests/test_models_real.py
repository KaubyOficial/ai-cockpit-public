"""Story 10.1 — medição REAL dos níveis de modelo (gasta uso da assinatura e 1 modelo grátis).

Só roda com `COCKPIT_REAL=1` (ver conftest). 1 modelo por CLI (o mais barato) e 1 modelo grátis; o
`models --probe all` completo é feito à mão e não é automatizado.
"""
import pytest

from cockpit import models
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)   # a fixture `isolated` trocou; login e chaves são do home verdadeiro
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    return cfgmod.load_config(), models.load_models(), tmp_path / "models-probe.json"


def test_real_claude_code_cheapest_tier(real):
    cfg, table, out_file = real
    out = models.run_probe("claude_code", cfg, {"claude_code": {"simples": table["claude_code"]["simples"]}},
                           path=out_file)
    rec = out["backends"]["claude_code"]["simples"]
    assert rec["ok"] is True, rec
    assert rec["answered_by"] == "claude-haiku-5-5"
    assert rec["tool_ok"] is True, rec


def test_real_codex_cheapest_tier_runs_the_asked_model(real):
    cfg, table, out_file = real
    out = models.run_probe("codex", cfg, {"codex": {"simples": table["codex"]["simples"]}}, path=out_file)
    rec = out["backends"]["codex"]["simples"]
    assert rec["ok"] is True, rec
    assert rec["answered_by"] == "gpt-6-luna"   # lido da sessão gravada pelo Codex, não do pedido
    assert rec["tool_ok"] is True, rec


def test_real_free_http_model(real):
    cfg, table, out_file = real
    out = models.run_probe("groq", cfg, {"groq": {"dia": table["groq"]["dia"]}}, path=out_file)
    rec = out["backends"]["groq"]["dia"]
    assert rec["ok"] is True and rec["tool_ok"] is True, rec
    assert rec["tokens_in"] and rec["ms"] is not None


def test_real_switch_keeps_the_conversation_claude_code(real):
    cfg, table, out_file = real
    result = models.probe_switch("claude_code", cfg, table["claude_code"]["simples"], table["claude_code"]["dia"])
    assert result["remembered"] is True, result
    assert result["model_2"] == "claude-sonnet-5-5"

