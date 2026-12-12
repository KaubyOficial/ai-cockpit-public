"""Story 4.2: o MCP da memória só vai nas chamadas do cockpit, sem token no comando."""
import json

import pytest

from cockpit import cli_backends as cli


@pytest.fixture
def memory_on(tmp_path, monkeypatch):
    data = tmp_path / "ai-memory"
    (data / "auth-tokens").mkdir(parents=True)
    (data / "auth-tokens" / "default").write_text("SEGREDO-NAO-VAZA", encoding="utf-8")
    exe = tmp_path / "ai-memory.exe"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AI_MEMORY_DATA_DIR", str(data))
    monkeypatch.setattr(cli.shutil, "which", lambda name: str(exe) if name == "ai-memory" else None)
    return exe


def claude(cfg=None):
    backend = cli.ClaudeCodeBackend("claude_code", cfg or {"model": "sonnet"})
    backend.executable = lambda: ["claude"]
    return backend


def codex(cfg=None):
    backend = cli.CodexBackend("codex", cfg or {})
    backend.executable = lambda: ["codex"]
    return backend


CHAT = {"mode": "read", "cli_session": {}}


def test_memory_off_without_token(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MEMORY_DATA_DIR", str(tmp_path / "vazio"))
    assert cli.memory_bridge() is None
    assert "--mcp-config" not in claude({"model": "sonnet", "memory_mcp": True}).command(CHAT)
    assert not any("mcp_servers" in a for a in codex({"memory_mcp": True}).command(CHAT))


def test_default_is_off_even_with_memory_configured(memory_on):
    assert "--mcp-config" not in claude().command(CHAT)
    assert not any("mcp_servers" in a for a in codex().command(CHAT))


def test_claude_gets_mcp_config_inline_without_token(memory_on):
    cmd = claude({"model": "sonnet", "memory_mcp": True}).command(CHAT)
    config = json.loads(cmd[cmd.index("--mcp-config") + 1])
    server = config["mcpServers"]["ai-memory"]
    assert server["type"] == "stdio" and server["args"][0] == "mcp-bridge"
    assert "--strict-mcp-config" in cmd
    assert "SEGREDO" not in " ".join(cmd)
    assert cmd[cmd.index("--mcp-config") + 2].startswith("--")  # a flag variádica não engole a próxima


def test_codex_gets_mcp_overrides_without_token(memory_on):
    cmd = codex({"memory_mcp": True}).command(CHAT)
    joined = " ".join(cmd)
    assert "mcp_servers.ai-memory.command=" in joined and "mcp-bridge" in joined
    assert "SEGREDO" not in joined and "--ignore-user-config" in cmd


def test_switch_off_per_backend(memory_on):
    assert "--mcp-config" not in claude({"model": "sonnet", "memory_mcp": False}).command(CHAT)
    assert not any("mcp_servers" in a for a in codex({"memory_mcp": False}).command(CHAT))
    assert cli.memory_bridge() is not None  # a ponte existe; só o backend não a pede


def test_init_accepts_only_the_memory_server():
    parser = cli._StreamParser("claude_code", ".")
    parser._init({"session_id": "s", "model": "m", "mcp_servers": [{"name": "ai-memory", "status": "connected"}]})
    with pytest.raises(RuntimeError, match="MCP"):
        parser._init({"mcp_servers": [{"name": "ai-memory"}, {"name": "outro"}]})


def test_codex_passes_hook_trust_from_user_config(home, monkeypatch):
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(
        'model = "x"\n[hooks.state]\n[hooks.state.\'C:/home/.codex/hooks.json:stop:0:0\']\n'
        'trusted_hash = "sha256:abc"\n[mcp_servers.outro]\ncommand = "y"\n', encoding="utf-8")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    cmd = codex().command(CHAT)
    value = next(a for a in cmd if a.startswith("hooks.state="))
    assert "sha256:abc" in value and "hooks.json:stop:0:0" in value
    assert "--ignore-user-config" in cmd                      # o isolamento continua
    assert not any("outro" in a or 'model="x"' in a for a in cmd)  # só a confiança passa
    assert value.startswith("hooks.state={") and cmd[cmd.index(value) - 1] == "-c"


def test_codex_without_trust_adds_nothing(home, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert not any(a.startswith("hooks.state=") for a in codex().command(CHAT))
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text("isto não é toml [", encoding="utf-8")
    assert not any(a.startswith("hooks.state=") for a in codex().command(CHAT))
