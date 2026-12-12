"""Safety net: no test may reach the paid Claude API with the real key on this machine."""
import pytest


@pytest.fixture(autouse=True)
def _no_real_anthropic_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_FALLBACK_KEY_FILE", str(tmp_path / "no-anthropic-key" / "missing.key"))
