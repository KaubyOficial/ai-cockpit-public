"""34.1 (EPIC 34, D15) — chamadas enxutas na camada compartilhada.

O comando de `runtime.claude` é o de 05/11, byte a byte, enquanto a chave estiver desligada
(`AI_FALLBACK_LEAN` ausente e `lean` não passado). Ligada, entram `--setting-sources ""` e um
`--system-prompt` curto — e NUNCA numa chamada com `--agent` (o agente de projeto mora em
`.claude/agents`, que é uma fonte de configuração, e traz o próprio system prompt).
"""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("runtime_lean", Path(__file__).parents[1] / "runtime.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

#: o comando de hoje (05/11), escrito À MÃO — se alguém mexer no default, isto quebra
HOJE_SEM_AGENTE = ["-p", "--strict-mcp-config", "--settings", '{"disableAllHooks": true}',
                   "--output-format", "text", "--tools", "", "--model", "sonnet"]
HOJE_COM_AGENTE = ["-p", "--strict-mcp-config", "--settings", '{"disableAllHooks": true}',
                   "--output-format", "text", "--tools", "", "--agent", "seo-yt-de"]


@pytest.fixture
def capturado(monkeypatch):
    visto = {}

    def falso(args, prompt, cwd, timeout, env=None):
        visto["cmd"] = list(args)
        visto["prompt"] = prompt
        return "ok"
    monkeypatch.setattr(r, "_run", falso)
    monkeypatch.setattr(r.shutil, "which", lambda _n: "claude")
    monkeypatch.delenv(r.LEAN_ENV, raising=False)
    return visto


def test_default_e_o_comando_de_hoje(capturado, tmp_path):
    r.claude("p", cwd=tmp_path)
    assert capturado["cmd"][0] == "claude" and capturado["cmd"][1:] == HOJE_SEM_AGENTE
    r.claude("p", cwd=tmp_path, agent="seo-yt-de")
    assert capturado["cmd"][1:] == HOJE_COM_AGENTE


def test_lean_liga_so_sem_agente(capturado, tmp_path):
    r.claude("p", cwd=tmp_path, lean=True)
    cmd = capturado["cmd"]
    assert cmd[1:1 + len(HOJE_SEM_AGENTE)] == HOJE_SEM_AGENTE        # o de hoje continua inteiro
    assert cmd[1 + len(HOJE_SEM_AGENTE):] == ["--setting-sources", "", "--system-prompt",
                                              r.LEAN_SYSTEM_PROMPT]
    assert "--bare" not in cmd


def test_lean_nunca_com_agente(capturado, tmp_path):
    r.claude("p", cwd=tmp_path, agent="seo-yt-de", lean=True)
    assert capturado["cmd"][1:] == HOJE_COM_AGENTE
    r.claude("p", cwd=tmp_path, agent="seo-yt-de", lean=False)
    assert capturado["cmd"][1:] == HOJE_COM_AGENTE


def test_lean_com_imagem_mantem_read(capturado, tmp_path):
    r.claude("p", cwd=tmp_path, images=("a.jpg",), lean=True)
    cmd = capturado["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "Read"
    assert "--setting-sources" in cmd


@pytest.mark.parametrize("valor,ligado", [("1", True), ("true", True), ("YES", True), ("on", True),
                                          ("0", False), ("", False), ("nao", False)])
def test_env_liga_e_desliga(capturado, tmp_path, monkeypatch, valor, ligado):
    monkeypatch.setenv(r.LEAN_ENV, valor)
    r.claude("p", cwd=tmp_path)
    assert ("--setting-sources" in capturado["cmd"]) is ligado


def test_argumento_ganha_do_env(capturado, tmp_path, monkeypatch):
    monkeypatch.setenv(r.LEAN_ENV, "1")
    r.claude("p", cwd=tmp_path, lean=False)
    assert capturado["cmd"][1:] == HOJE_SEM_AGENTE


def test_complete_repassa_lean_so_quando_dado(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AI_FALLBACK_ENABLED", raising=False)
    visto = []
    monkeypatch.setattr(r, "claude", lambda prompt, **kw: visto.append(kw) or "ok")
    assert r.complete("p", cwd=tmp_path) == "ok"
    assert "lean" not in visto[-1]                 # stub com a assinatura antiga segue valendo
    assert r.complete("p", cwd=tmp_path, lean=True) == "ok"
    assert visto[-1]["lean"] is True
    assert r.complete("p", cwd=tmp_path, lean=False) == "ok"
    assert visto[-1]["lean"] is False


def test_complete_com_primary_proprio_ignora_lean(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AI_FALLBACK_ENABLED", raising=False)
    assert r.complete("p", cwd=tmp_path, lean=True, primary=lambda: "meu") == "meu"
