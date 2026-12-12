"""Story 9.5 — 2 comandos do Claude Code que passam no `claude -p` do cockpit, de verdade.

Só rodam com `COCKPIT_REAL=1`. Os dois não usam modelo ($0, sem turnos; medido):
`/reload-skills` e `/mcp`. O texto sai pela cadeia do cockpit como resposta normal do chat."""
import re

import pytest

from cockpit import chain, chats, cli_backends, commands, procs
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["backends"]["claude_code"]["model"] = "haiku"
    cfg["backends"]["claude_code"]["timeout_seconds"] = 120
    backend = cli_backends.make("claude_code", cfg["backends"]["claude_code"])
    assert backend.available() == (True, "")
    project = tmp_path / "projeto-real"
    project.mkdir()
    yield cfg, {"claude_code": backend}, project
    procs.kill_all()
    assert procs.running() == []


def run(cfg, table, project, text):
    cid = chats.new_chat("claude_code", "haiku", project_dir=str(project))["id"]
    events = list(chain.run(cid, text, config=cfg, backends=table))
    assert events[-1]["type"] == "done", events[-1]
    return events[-1]["text"]


def test_listed_as_working_and_reload_skills_runs_without_the_model(real):
    cfg, table, project = real
    entry = [e for e in commands.list_commands(is_claude_code=True) if e["name"] == "reload-skills"][0]
    assert entry["works"] is True and entry["source"] == "claude"
    text = run(cfg, table, project, "/reload-skills")
    assert re.match(r"^Reloaded skills: \d+ skills available", text.strip()), text


def test_listed_as_working_and_mcp_runs_without_the_model(real):
    cfg, table, project = real
    assert [e for e in commands.list_commands(is_claude_code=True) if e["name"] == "mcp"][0]["works"] is True
    text = run(cfg, table, project, "/mcp")
    assert "Usage: /mcp [reconnect|enable|disable" in text, text
