"""Entrada de teste do servidor: `python serve_with_fakes.py serve --services --port N`.

Igual a `python -m cockpit`, só que o FCC e o ai-memory que o servidor sobe são os falsos
(`fake_fcc.py`, `fake_ai_memory.py`): nenhum teste da Story 6.2 toca o FCC, o ai-memory ou as
chaves do dono. Herda COCKPIT_DATA_DIR / COCKPIT_CONFIG_DIR / HOME do pytest.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from cockpit import __main__ as cli  # noqa: E402
from cockpit import fcc, memory_server  # noqa: E402

fcc.executable = lambda: [sys.executable, str(HERE / "fake_fcc.py")]
memory_server.executable = lambda settings=None: [sys.executable, str(HERE / "fake_ai_memory.py")]

if __name__ == "__main__":
    sys.exit(cli.main(sys.argv[1:]))
