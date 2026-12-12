"""Story 8.6 — chamadas REAIS ao Claude Code (gastam uso; haiku, prompts mínimos).

Só rodam com `COCKPIT_REAL=1`. A pasta do chat é o próprio `ai-cockpit` (repo git próprio):
é o caso que o spike 8.6 mostrou que NÃO enxergava os comandos da pasta pai e que o
`--add-dir` conserta. Nada é escrito e nenhum comando de skill é executado: cada prompt pede só
o título/uma leitura.
"""
from pathlib import Path

import pytest

from cockpit import chain, chats, cli_backends, procs, skills
from cockpit import config as cfgmod
from conftest import REAL_HOME

pytestmark = pytest.mark.real

REPO = Path(__file__).resolve().parent.parent
WORKSPACE = REPO.parent
NO_RUN = "Do not run any command or tool besides what is asked. "


@pytest.fixture
def real(tmp_path, monkeypatch):
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, REAL_HOME)
    monkeypatch.setenv("AI_FALLBACK_STATE_DIR", str(tmp_path / "state"))
    cfg = cfgmod.load_config()
    cfg["backends"]["claude_code"]["model"] = "haiku"
    cfg["backends"]["claude_code"]["timeout_seconds"] = 240
    backend = cli_backends.make("claude_code", cfg["backends"]["claude_code"])
    assert backend.available() == (True, "")
    yield cfg, {"claude_code": backend}, backend
    procs.kill_all()
    assert procs.running() == []


def talk(chat, text, cfg, table):
    events = list(chain.run(chat["id"], text, config=cfg, backends=table))
    assert events[-1]["type"] == "done", events[-1]
    return events[-1]["text"]


def test_global_skill_humanizer_runs_in_the_cockpit_chat(real):
    cfg, table, _ = real
    chat = chats.new_chat("claude_code", "haiku", project_dir=str(REPO))
    answer = talk(chat, "/humanizer " + NO_RUN + "Reply only with the first heading line of these "
                  "instructions, verbatim.", cfg, table)
    assert "Humanizer" in answer


def test_project_skill_runs_from_a_chat_in_a_repo_of_its_own_thanks_to_add_dir(real):
    """`/status-gold` só lê (mostra as filas da planilha); aqui o prompt pede só o título dele,
    então nada é executado. Sem o --add-dir o spike mediu: 'não está instalado nesta sessão'."""
    cfg, table, backend = real
    assert skills.claude_add_dirs(str(REPO)) == [str(WORKSPACE)]
    chat = chats.new_chat("claude_code", "haiku", project_dir=str(REPO))
    assert "--add-dir" in backend.command(chat)
    answer = talk(chat, "/status-gold " + NO_RUN + "Reply only with the first heading line of these "
                  "instructions, verbatim.", cfg, table)
    assert "status-gold" in answer.lower() or "GOLD" in answer


def test_add_dir_lets_read_only_mode_read_the_ancestor_folder(real):
    cfg, table, _ = real
    chat = chats.new_chat("claude_code", "haiku", project_dir=str(REPO))
    answer = talk(chat, "Use the Read tool on the file " + str(WORKSPACE / "CLAUDE.md") + " and reply "
                  "with its first line only. If you cannot read it, reply exactly: CANNOT_READ", cfg, table)
    assert "CANNOT_READ" not in answer and "Claude Code" in answer


def test_mcp_chat_reads_drive_with_only_read_tools_approved(real):
    cfg, table, backend = real
    chat = chats.new_chat("claude_code", "haiku", project_dir=str(REPO), mcp=True)
    cmd = backend.command(chat)
    assert "--strict-mcp-config" not in cmd
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert allowed == list(cli_backends.MCP_READ_TOOLS)
    writes = {"create_file", "update_file", "share_file", "trash_file", "copy_file", "create", "update", "delete", "batch"}
    assert not [t for t in allowed if t.rsplit("__", 1)[1] in writes]
    answer = talk(chat, "Use the Google Drive list_recent_files tool with pageSize 1. Reply only with "
                  "YES if it returned at least one file, otherwise NO_FILE. If you have no such tool "
                  "reply NO_TOOL.", cfg, table)
    assert "YES" in answer.upper() and "NO_TOOL" not in answer.upper()
