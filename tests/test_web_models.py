"""Story 10.2 — o seletor de nível na tela (checagens estáticas; a lógica pura está em tests/js/models.test.js)."""
import subprocess
import shutil
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"
JS = Path(__file__).resolve().parent / "js"


def read(name):
    return (WEB / name).read_bytes().decode("utf-8")


def test_models_js_is_loaded_before_app_js():
    html = read("index.html")
    assert 0 < html.index("models.js") < html.index("app.js")


def test_selector_pieces_exist_in_the_app():
    app = read("app.js")
    for piece in ("function renderTier", "function setTier", "function loadModels", "/api/models",
                  "body.tier = src.chat.tier", "view.liveModel = ev.model", "fallbackTierText"):
        assert piece in app, piece
    assert "// COMMANDS-CACHE-BEGIN" in app and "// COMMANDS-CACHE-END" in app


def test_model_command_opens_the_tier_selector_not_only_the_gear():
    app = read("app.js")
    block = app[app.index('else if (name === "model")'):]
    block = block[:block.index('else if (name === "clear"')]
    assert "view.tierOpen = true" in block and "Abri o ⚙ deste chat: escolha o backend" not in block


def test_tier_text_goes_through_textcontent_only():
    app = read("app.js")
    start = app.index("function renderTier")
    body = app[start:app.index("async function loadModels")]
    assert "innerHTML" not in body and "insertAdjacentHTML" not in body


@pytest.mark.skipif(shutil.which("node") is None, reason="sem node")
def test_models_js_unit_tests_pass():
    out = subprocess.run(["node", str(JS / "models.test.js")], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
