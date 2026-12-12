"""Comandos do `/` do campo de escrita (Story 9.5).

`GET /api/commands?chat=<id>` junta três fontes numa lista só, na ordem das seções da tela:

- `claude`: comandos embutidos do Claude Code. É uma TABELA ESTÁTICA (`CLAUDE_BUILTINS`), tirada
  de uma medição (Claude Code 2.1.322). Nome desconhecido NÃO
  pode ir ao modelo (o `claude -p` responde por ele e gasta uma chamada), então a tela só envia o
  que está nesta lista. A lista muda a cada versão do Claude Code: reconferir pelo evento
  `system/init` e pela página de comandos quando ele atualizar (o spike diz como).
- `skill`: skills de arquivo (`cockpit/skills.py`, as mesmas do Épico 08) + as skills embutidas do
  Claude Code (tabela `CLAUDE_BUILTINS` com seção "skill"; não têm arquivo para injetar).
- `cockpit`: os 6 que o cockpit faz por conta própria (`COCKPIT_COMMANDS`).

Cada item: {name, description, source: "claude"|"skill"|"cockpit", works, why, scope?}. `works: false`
= aparece cinza (`why` diz o motivo: "só no terminal" ou "só no Claude Code").

Também as duas operações que mexem no chat no servidor: `/clear` e `/compact` (`run_chat_command`).
A conversa antiga NUNCA é apagada: vira outro chat guardado ("abrir antigo…").
Usa só funções públicas de `chats.py` e `handoff.py` (e o fechamento da memória, que o servidor passa).
"""
from datetime import datetime, timezone

from . import chats, handoff, skills
from .logsetup import get_logger

log = get_logger("commands")

CLAUDE_CODE_VERSION = "2.1.322"   # em que a tabela foi medida
WHY_TERMINAL = "só no terminal"
WHY_CLAUDE = "só no Claude Code"
WHY_SAME_NAME = "mesmo nome de um comando embutido do Claude Code"

# (seção, nome, descrição (1ª frase da doc oficial, em inglês), classe: passes | terminal)
# Tabela medida no Claude Code 2.1.322. Os 6 "cockpit faz" não entram aqui.
CLAUDE_BUILTINS = (
    ("builtin", "advisor", "Enable or disable the advisor tool, which consults a second model for guidance at key moments during a task", "terminal"),
    ("builtin", "agents", "Print a reminder to ask Claude to create or manage subagents, or to edit .claude/agents/ or ~/.claude/agents/ directly", "passes"),
    ("builtin", "auto-mode-setup", "Draft autoMode.environment entries from your project and recent sessions, then review the draft and save it to your user settings", "terminal"),
    ("builtin", "autocompact", "Set the auto-compact window: how full the context window gets before Claude Code compacts automatically", "terminal"),
    ("builtin", "color", "Set the prompt bar color for the current session", "terminal"),
    ("builtin", "config", "Open the Settings interface to adjust theme, model, output style, and other preferences", "terminal"),
    ("builtin", "output-style", "List output styles or switch to one, for example /output-style concise", "terminal"),
    ("builtin", "effort", "Set the effort level: low to xhigh, max, or auto; status prints it", "passes"),
    ("builtin", "fast", "Toggle fast mode on or off", "terminal"),
    ("builtin", "focus", "Toggle the focus view, which shows only your last prompt, a one-line tool-call summary with edit diffstats, and the final response", "terminal"),
    ("builtin", "heapdump", "Write a JavaScript heap snapshot and a memory breakdown to ~/Desktop, or your home directory on Linux without a Desktop folder, for diagnosing high me…", "terminal"),
    ("builtin", "init", "Initialize project with a CLAUDE.md guide", "passes"),
    ("builtin", "mcp", "Manage MCP server connections and OAuth authentication", "passes"),
    ("builtin", "import", "Bring configuration from OpenAI Codex, Google Gemini CLI, or Cursor on your machine into Claude Code, including instruction files, MCP servers, comman…", "terminal"),
    ("builtin", "__remote-workflow", "(comando interno; sem descrição em nenhuma fonte)", "terminal"),
    ("builtin", "workflow-launch-exec", "(comando interno; sem descrição em nenhuma fonte)", "terminal"),
    ("builtin", "reload-plugins", "Reload all active plugins to apply pending changes without restarting", "passes"),
    ("builtin", "reload-skills", "Re-scan skill and command directories so skills added or changed on disk during the session become available without restarting", "passes"),
    ("builtin", "rename", "Rename the current session and show the name on the prompt bar", "passes"),
    ("builtin", "ultrareview", "Run a deep, multi-agent code review in a cloud sandbox with ultrareview", "terminal"),
    ("builtin", "usage-credits", "Configure usage credits, or request them from your admin, when you hit a limit", "terminal"),
    ("builtin", "extra-usage", "(comando interno; sem descrição em nenhuma fonte)", "terminal"),
    ("builtin", "insights", "Generate an HTML report analyzing your recent sessions on this machine: which projects you work in, how you use Claude Code, where things go wrong, an…", "terminal"),
    ("builtin", "recap", "Generate a one-line summary of the current session on demand", "passes"),
    ("builtin", "skill-doctor", "Show what each of your skills costs in context and how often it gets used, so you can find skills to turn off", "passes"),
    ("builtin", "goal", "Set a goal: Claude keeps working across turns until the condition is met or the goal clears for another reason", "passes"),
    ("builtin", "design-consent", "(comando interno; sem descrição em nenhuma fonte)", "terminal"),
    ("builtin", "design-revoke", "(comando interno; sem descrição em nenhuma fonte)", "terminal"),
    ("builtin", "list-agents", "List the subagents, agent team teammates, and other Claude Code sessions Claude can message, with the name to use for each", "passes"),
    ("builtin", "team-onboarding", "Generate a team onboarding guide from your Claude Code usage history", "terminal"),
    ("builtin", "add-dir", "Add a working directory for file access during the current session", "terminal"),
    ("builtin", "artifacts", "List the artifacts you own or that are shared with you, then attach one to the session, open it in your browser, or copy its link", "terminal"),
    ("builtin", "autofix-pr", "Spawn a cloud session that watches the current branch's PR and pushes fixes when CI fails or reviewers leave comments", "terminal"),
    ("builtin", "background", "Detach the current session to run as a background agent and free this terminal", "terminal"),
    ("builtin", "branch", "Create a branch of the current conversation at this point, so you can try a different direction without losing the conversation as it stands", "terminal"),
    ("builtin", "btw", "Ask a side question about the current session without adding to the conversation", "terminal"),
    ("builtin", "bug", "Report a bug or share your conversation", "terminal"),
    ("builtin", "cd", "Move this session to a new working directory, keeping the conversation", "terminal"),
    ("builtin", "chrome", "Configure Claude in Chrome settings", "terminal"),
    ("builtin", "copy", "Copy the last assistant response to clipboard", "terminal"),
    ("builtin", "design-login", "Authorize design-system access for /design-sync with your claude.ai account", "terminal"),
    ("builtin", "desktop", "Continue the current session in the Claude Code Desktop app", "terminal"),
    ("builtin", "diff", "Review the changes in your working tree, including the edits Claude has made so far", "terminal"),
    ("builtin", "exit", "Exit the CLI. In an attached background session, this detaches and the session keeps running", "terminal"),
    ("builtin", "export", "Export the current conversation as plain text", "terminal"),
    ("builtin", "feedback", "Send product feedback about Claude Code", "terminal"),
    ("builtin", "fork", "Copy the current conversation into a new background session and keep working here", "terminal"),
    ("builtin", "help", "Show help and available commands", "terminal"),
    ("builtin", "hooks", "View hook configurations", "terminal"),
    ("builtin", "ide", "Manage IDE integrations and show status", "terminal"),
    ("builtin", "install-github-app", "Install the Claude GitHub App for a repository, with an optional step to set up GitHub Actions workflows and secrets", "terminal"),
    ("builtin", "install-slack-app", "Install the Claude Slack app", "terminal"),
    ("builtin", "keybindings", "Open your keyboard shortcuts file", "terminal"),
    ("builtin", "login", "Sign in to your Anthropic account", "terminal"),
    ("builtin", "logout", "Sign out from your Anthropic account", "terminal"),
    ("builtin", "memory", "Edit CLAUDE.md files, enable or disable auto memory, and view auto memory entries", "terminal"),
    ("builtin", "mobile", "Show QR code to download the Claude mobile app", "terminal"),
    ("builtin", "passes", "Share a free week of Claude Code with friends", "terminal"),
    ("builtin", "permissions", "Manage allow, ask, and deny rules for tool permissions", "terminal"),
    ("builtin", "plan", "Enter plan mode directly from the prompt", "terminal"),
    ("builtin", "plugin", "Manage Claude Code plugins", "terminal"),
    ("builtin", "powerup", "Discover Claude Code features through quick interactive lessons with animated demos", "terminal"),
    ("builtin", "pr-comments", "Removed in v2.1.91. Ask Claude directly to view pull request comments instead", "terminal"),
    ("builtin", "privacy-settings", "View and update your privacy settings", "terminal"),
    ("builtin", "radio", "Open Claude FM lo-fi radio in your browser", "terminal"),
    ("builtin", "rate-limit-options", "Show ways to keep working when a claude.ai usage limit blocks a request: wait and continue automatically when the limit resets, add usage credits, or …", "terminal"),
    ("builtin", "release-notes", "View the changelog in an interactive version picker", "terminal"),
    ("builtin", "remote-control", "Make this session available for Remote Control from claude.ai", "terminal"),
    ("builtin", "remote-env", "Choose the default cloud environment for cloud sessions you start from the CLI", "terminal"),
    ("builtin", "restart", "Restart Claude Code and resume this session, which applies an installed update", "terminal"),
    ("builtin", "resume", "Resume a conversation by ID or name, or open the session picker", "terminal"),
    ("builtin", "review", "Alias of /code-review: reviews the current diff, or a PR number, branch, or path you pass, such as /review 1234, and takes the same effort levels and …", "passes"),
    ("builtin", "rewind", "Rewind the conversation and/or code to a previous point, or summarize from a selected message", "terminal"),
    ("builtin", "sandbox", "Toggle sandbox mode", "terminal"),
    ("builtin", "scroll-speed", "Adjust mouse wheel scroll speed interactively", "terminal"),
    ("builtin", "security-review", "Analyze the changes on your current branch for security vulnerabilities", "terminal"),
    ("builtin", "setup-bedrock", "Configure Amazon Bedrock authentication, region, and model pins through an interactive wizard", "terminal"),
    ("builtin", "setup-vertex", "Configure Google Cloud's Agent Platform authentication, project, region, and model pins through an interactive wizard", "terminal"),
    ("builtin", "skills", "List available skills", "terminal"),
    ("builtin", "stats", "Alias for /usage", "passes"),
    ("builtin", "status", "Open the Settings interface on the Status tab, showing version, model, account, and connectivity", "terminal"),
    ("builtin", "statusline", "Configure Claude Code's status line", "terminal"),
    ("builtin", "stickers", "Order Claude Code stickers", "terminal"),
    ("builtin", "stop", "Stop the background session you're attached to, or the one you send it to as a peek reply; the transcript and any worktree are kept", "terminal"),
    ("builtin", "subtask", "Spawn a forked subagent: a background subagent that inherits the full conversation and works on the task while you keep working", "terminal"),
    ("builtin", "tasks", "View and manage background work in the current session, including subagents that have finished", "terminal"),
    ("builtin", "teleport", "Pull a cloud session into this terminal", "terminal"),
    ("builtin", "terminal-setup", "Install a Shift+Enter keybinding for newlines in VS Code, Cursor, Devin Desktop, Alacritty, or Zed", "terminal"),
    ("builtin", "theme", "Change the color theme", "terminal"),
    ("builtin", "tui", "Set the terminal UI renderer and relaunch into it with your conversation intact", "terminal"),
    ("builtin", "ultraplan", "Removed", "terminal"),
    ("builtin", "upgrade", "Open the upgrade page in your browser to switch to a higher plan tier", "terminal"),
    ("builtin", "vim", "Removed in v2.1.92. To toggle between Vim and Normal editing modes, use /config → Editor mode", "terminal"),
    ("builtin", "voice", "Toggle voice dictation, or enable it in a specific mode", "terminal"),
    ("builtin", "web-setup", "Connect your GitHub account for cloud sessions using your local gh CLI credentials", "terminal"),
    ("builtin", "workflows", "Open the workflow progress view to watch, pause, resume, or save running and completed workflows", "terminal"),
    ("skill", "artifact-capabilities", "Load the reference for the runtime capabilities a published artifact can use, such as calling your connectors or offering a file download, including w…", "terminal"),
    ("skill", "artifact-diagramming", "Load diagramming guidance for Claude to follow in artifacts: when a diagram helps, what to draw, and how to write inline SVG that stays legible in lig…", "terminal"),
    ("skill", "batch", "Orchestrate large-scale changes across a codebase in parallel", "passes"),
    ("skill", "claude-api", "Load Claude API and Managed Agents reference material for your project's language", "passes"),
    ("skill", "claude-in-chrome", "Have Claude carry out a task in your browser, such as testing a page, filling a form, or reading console logs, through Claude in Chrome", "terminal"),
    ("skill", "code-review", "Review the current diff, or a PR number, branch, or path you pass, for correctness bugs", "passes"),
    ("skill", "dataviz", "Design guidance for charts, graphs, and dashboards", "passes"),
    ("skill", "debug", "Enable debug logging for the current session and troubleshoot issues by reading the session debug log", "passes"),
    ("skill", "design-sync", "Convert your repo's React design system and upload it to Claude Design, so designs it produces use your real components", "passes"),
    ("skill", "doctor", "Run a setup checkup that diagnoses installation, settings, extension, and CLAUDE.md problems and proposes fixes that Claude applies after you confirm", "terminal"),
    ("skill", "fewer-permission-prompts", "Scan your transcripts for common read-only Bash and MCP tool calls, then add a prioritized allowlist to project .claude/settings.json to reduce permis…", "passes"),
    ("skill", "loop", "Run a prompt repeatedly while the session stays open", "passes"),
    ("skill", "run", "Launch and drive your project's app to see a change working, not only passing tests", "passes"),
    ("skill", "run-skill-generator", "Teach /run and /verify how to build, launch, and drive your project's app from a clean environment by writing a per-project skill", "passes"),
    ("skill", "simplify", "Review the changed code for cleanup opportunities and apply the fixes", "passes"),
    ("skill", "slides", "Make a new presentation as a Claude Slides artifact filled from your brief, for example /slides a quarterly review of the platform team", "terminal"),
    ("skill", "update-config", "Describe a settings change, such as allowing a command, setting an environment variable, or adding a hook, and Claude edits the matching settings.json…", "passes"),
    ("skill", "verify", "Confirm a code change does what it should by building your project's app, running it, and observing the result, rather than relying on tests or type c…", "passes"),
    ("skill", "workflow-authoring", "Load the reference for writing dynamic workflow scripts: the script API, resume behavior, quality patterns, and worked examples", "passes"),
    ("skill", "design", "Grant Claude access to Claude Design, or withdraw it", "passes"),
    ("skill", "schedule", "Create, update, list, or run cloud scheduled tasks, formerly routines", "passes"),
    ("skill", "plugin-authoring", "Load the reference Claude works from to write a mod", "passes"),
    ("skill", "deep-research", "Fan out web searches on a question, fetch and cross-check sources, and synthesize a cited report", "passes"),
)

COCKPIT_COMMANDS = (
    ("usage", "Cota e saldo de todas as IAs (o mesmo do ◔), dentro do chat"),
    ("clear", "Conversa nova neste chat, com a mesma configuração (a antiga fica em “abrir antigo…”)"),
    ("model", "Abre o seletor de nível do modelo deste chat (simples · dia a dia · parrudo · mais inteligente)"),
    ("cost", "Tokens gastos neste chat (entrada e saída, por IA)"),
    ("context", "Tamanho aproximado do histórico que o cockpit guarda deste chat"),
    ("compact", "Resume a conversa e abre uma sessão nova com o resumo (a antiga fica em “abrir antigo…”)"),
)
CHAT_COMMANDS = ("clear", "compact")  # os que o servidor executa (POST /api/chats/<id>/command)


class CommandError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def builtin_names():
    return {name for _section, name, _desc, _cls in CLAUDE_BUILTINS}


def list_commands(*, is_claude_code, folder=None, home=None):
    """Lista na ordem das seções: Claude Code, Skills, Cockpit (por nome dentro de cada uma).
    `is_claude_code`: o backend do chat é o Claude Code (só nele os embutidos rodam)."""
    out = []

    def builtin(section, name, description, cls):
        if cls == "terminal":
            works, why = False, WHY_TERMINAL
        elif not is_claude_code:
            works, why = False, WHY_CLAUDE
        else:
            works, why = True, ""
        return {"name": name, "description": description, "source": section, "works": works, "why": why}

    claude = [builtin("claude", n, d, c) for s, n, d, c in CLAUDE_BUILTINS if s == "builtin"]
    embedded_skills = [builtin("skill", n, d, c) for s, n, d, c in CLAUDE_BUILTINS if s == "skill"]
    taken = builtin_names()
    file_skills = []
    for item in skills.list_skills(folder, home):
        entry = {"name": item["name"], "description": item["description"], "source": "skill",
                 "works": True, "why": WHY_SAME_NAME if item["name"] in taken else "", "scope": item["source"]}
        file_skills.append(entry)
    skill_group = embedded_skills + file_skills
    for group in (claude, skill_group):
        group.sort(key=lambda e: (e["name"].lower(), e["source"], e.get("scope", "")))
    out += claude
    out += skill_group
    out += [{"name": n, "description": d, "source": "cockpit", "works": True, "why": ""} for n, d in COCKPIT_COMMANDS]
    return out


# ---------------------------------------------------------------- /clear e /compact (servidor)

def _archive(chat, label):
    """Guarda a conversa atual como OUTRO chat (fora das abas, em “abrir antigo…”). Devolve o id."""
    copy = chats.new_chat(chat["backend"], chat["model"], pane=None, project_dir=chat.get("project_dir"),
                          mode=chat.get("mode", "read"), paid=chat.get("paid", False), mcp=chat.get("mcp", False),
                          tier=chat.get("tier"), effort=chat.get("effort"))
    copy["messages"] = list(chat.get("messages") or [])
    copy["events"] = list(chat.get("events") or [])
    copy["cli_session"] = dict(chat.get("cli_session") or {})
    copy["memory"] = chat.get("memory")
    chats.save(copy)
    title = f"(antes do /{label}) {chats.display_title(chat)}"
    chats.rename(copy["id"], title[:chats.TITLE_MAX])
    return copy["id"]


def run_chat_command(name, chat_id, *, config=None, close_memory=None):
    """`/clear` ou `/compact` no chat. `close_memory`: função sem argumentos que fecha a conversa
    na memória (ai-memory); falha dela não impede o comando. Devolve {chat, archived, message}."""
    if name not in CHAT_COMMANDS:
        raise CommandError(404, "comando desconhecido")
    chat = chats.load(chat_id)
    messages = [m for m in chat.get("messages", []) if isinstance(m, dict)]
    if not messages:
        raise CommandError(409, "A conversa já está vazia." if name == "clear" else "Não há conversa para compactar.")
    summary = ""
    if name == "compact":
        summary = handoff.build_summary(messages, handoff.sources_of(messages), handoff.max_chars(config or {}))
        if not summary:
            raise CommandError(409, "Não há texto na conversa para resumir.")
    if close_memory is not None:
        try:
            close_memory()
        except Exception as exc:  # noqa: BLE001 - a memória fora do ar não trava o comando
            log.warning("memória não fechou em /%s (%s)", name, type(exc).__name__)
    archived = _archive(chat, name)
    fresh = chats.load(chat_id)
    fresh["cli_session"] = {}   # sessão nova: o CLI não retoma a antiga
    fresh["memory"] = None
    fresh["events"] = []
    if name == "clear":
        fresh["messages"] = []
        fresh["title"] = None
        message = "Conversa nova neste chat. A anterior ficou guardada (abrir antigo…)."
    else:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        n = len(messages)
        fresh["messages"] = [
            {"role": "user", "content": "/compact — resumo da conversa até aqui:\n\n" + summary,
             "backend": None, "model": None, "ts": now, "tokens": None},
            {"role": "assistant", "content": f"Conversa compactada: {n} mensagem(ns) viraram o resumo acima, que é o contexto desta sessão nova.",
             "backend": "cockpit", "model": "cockpit", "ts": now, "tokens": None},
        ]
        message = f"Conversa compactada ({n} mensagens → resumo). A anterior ficou guardada (abrir antigo…)."
    saved = chats.save(fresh)
    log.info("/%s no chat %s: arquivada em %s (%d mensagens)", name, chat_id, archived, len(messages))
    return {"chat": saved, "archived": archived, "message": message}
