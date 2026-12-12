"""Backends de CLI do AI Cockpit (Épico 02): agente numa pasta de projeto.

Mesma interface dos backends HTTP (`available()`, `send()` gerador de eventos),
com 2 diferenças que a cadeia (`chain.py`) conhece:

- `usable_for(chat)`: o chat precisa de `project_dir` existente; sem ela o backend é
  pulado (não é falha, não pausa a rota).
- eventos extras: `{"type": "tool", "name", "file", "detail"}` (o agente usou uma
  ferramenta; a tela mostra "editou X") e, no `done`, `cli_session` = `{chave: id}` da
  sessão da CLI, que a cadeia grava em `chat.cli_session` para a próxima mensagem retomar.

`ClaudeCodeBackend` (Story 2.1) usa as receitas MEDIDAS no spike 0.1 (flags e
armadilhas):

    só ler     claude -p --strict-mcp-config --output-format stream-json --verbose
                 --tools "Read,Grep,Glob,Agent" [--resume <id>]   (`Agent` = subagentes, que herdam o só ler: spike 10.3)
    pode editar  ... --permission-mode acceptEdits --allowedTools Bash [--resume <id>]
    pedindo      ... --permission-mode default --permission-prompt-tool mcp__cockpit_approval__approve
                     --mcp-config <ponte stdio do cockpit> [--resume <id>]   (Story 9.7, `approval.py`)

O prompt vai pelo stdin (flags variádicas engolem argumento solto: spike 2.3, item 6) e as
flags de modo se repetem em TODA chamada, inclusive nas retomadas. O login é o da
assinatura: as chaves de API e a URL base saem do ambiente do subprocesso
(`runtime._env()`); só `extra_env()` (a Story 2.3 aponta para o FCC) volta a entrar.
Falha de disponibilidade (limite, rede, login) vira `Unavailable`; o resto, erro comum.

`CodexBackend` (Story 2.2) usa as receitas MEDIDAS no spike 0.2 e na própria 2.2. O `resume`
não aceita `--sandbox`/`-s`: o modo vai por `-c sandbox_mode=...`, que vale também na
retomada, e o `resume` NÃO herda o sandbox da sessão original (sem a flag cai em read-only),
então o modo se repete em toda chamada:

    exec [resume] --json --skip-git-repo-check --ignore-user-config
         -c forced_login_method="chatgpt" -c model_provider="openai"
         -c windows.sandbox="elevated" -c sandbox_mode="read-only|workspace-write"
         [-m <modelo>] [<thread_id>] -        (o prompt vai pelo stdin)

`--ignore-user-config` deixa de fora plugins, MCP e `notify` do `~/.codex/config.toml` do
dono, mas leva junto o `[windows] sandbox = "elevated"` dele (sem isso todo comando do shell
cai em "blocked by policy", até a leitura), por isso `windows.sandbox` volta por `-c`.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from . import backends as backends_mod
from . import approval as approval_mod
from . import fcc, procs, quota_claude, skills
from .logsetup import get_logger

Backend = backends_mod.Backend
Unavailable = backends_mod.Unavailable
runtime = backends_mod.runtime
layer = backends_mod.layer

log = get_logger("cli")

DEFAULT_TIMEOUT = 900
DETAIL_MAX = 200
ERROR_MAX = 300
REASON_NO_EXE = "claude não encontrado no PATH"
REASON_NO_CODEX = "codex não encontrado (nem no PATH, nem no app da Microsoft Store)"
REASON_NO_DIR = "sem pasta de projeto"
PROBE_PROMPT = "Reply with exactly OK."

SANDBOX_MODES = {"read": "read-only", "edit": "workspace-write"}  # Codex (sem "ask": ver CodexBackend.mode_of)
MODE_FLAGS = {
    # `Agent` (a ferramenta de subagentes) é a única a mais: o subagente herda a lista, então também só lê
    # (spike 10.3: `Write is disabled for this session, in subagents as well as here`)
    "read": ["--tools", "Read,Grep,Glob,Agent"],
    "ask": ["--permission-mode", "default", "--permission-prompt-tool", approval_mod.BRIDGE_TOOL_FULL],
    "edit": ["--permission-mode", "acceptEdits", "--allowedTools", "Bash"],
}
# Espera de um clique pode levar minutos: o teto de uma chamada de ferramenta MCP sobe para 1 hora no
# ambiente do `claude` (o padrão dele não foi medido; 20 s funcionaram no spike 9.6).
# Ferramentas do subagente de CLI do `delegar` em "pedindo"/"pode editar": só as de trabalho na pasta. Medido 12/11 (Haiku,
# `system/init`): com esta lista o init traz só estas; ficam de fora Task/Agent, Workflow, SendMessage, ListAgents (criam
# ou falam com agentes: profundidade 1) e também CronCreate/Delete/List, ScheduleWakeup, Monitor, TaskStop, EnterWorktree,
# ExitWorktree, PushNotification, DesignSync, ReportFindings.
CLI_SUBAGENT_TOOLS = "Read,Grep,Glob,Edit,Write,NotebookEdit,Bash,PowerShell,WebFetch,WebSearch,Skill,ToolSearch"
APPROVAL_TOOL_TIMEOUT_MS = "3600000"
CODEX_NO_ASK = ("Codex ainda não pede permissão — escolha só ler ou pode editar sem pedir "
                "(o app-server do Codex carrega a config pessoal do dono)")
BRIDGE_SCRIPT = Path(__file__).with_name("approval_bridge.py")
DELEGATE_BRIDGE_SCRIPT = Path(__file__).with_name("delegate_bridge.py")

# Conectores da conta (chat com `mcp: true`, Story 8.6). SÓ leitura é pré-aprovada: no `-p` o
# modo "só ler" nega qualquer ferramenta MCP que não esteja em --allowedTools (spike 8.6, d_nostrict).
# Nomes conferidos no evento `init` de uma chamada real em 11/11. Ferramenta de escrita
# (create_file, update_file, share_file, trash_file, copy_file, Docs create/update/delete/batch)
# nunca entra aqui.
MCP_READ_TOOLS = (
    "mcp__claude_ai_Google_Drive__list_recent_files", "mcp__claude_ai_Google_Drive__search_files",
    "mcp__claude_ai_Google_Drive__read_file_content", "mcp__claude_ai_Google_Drive__get_file_metadata",
    "mcp__claude_ai_Google_Drive__download_file_content", "mcp__claude_ai_Google_Drive__get_file_permissions",
    "mcp__claude_ai_Google_Drive__list_shared_drives", "mcp__claude_ai_Google_Drive__get_shared_drive_metadata",
    "mcp__claude_ai_Claude_Docs__read", "mcp__claude_ai_Claude_Docs__query",
    "mcp__claude_ai_Claude_Docs__export", "mcp__claude_ai_Claude_Docs__guide",
)
MCP_COST_WARNING = ("Ligar os conectores (Drive, Docs) custa +~17 mil tokens por volta, medidos em 11/11 "
                    "(cerca de 2,7 vezes mais). Só leitura é liberada; escrever nunca.")


class CliBackend(Backend):
    """Base dos backends de CLI: pasta do projeto, ambiente limpo e disponibilidade."""

    kind = "cli"
    exe_name = ""
    session_key = ""

    # ---- disponibilidade

    def executable(self):
        """Lista de argv que inicia a CLI (os testes trocam por um CLI falso)."""
        found = shutil.which(self.exe_name)
        return [found] if found else None

    def missing_reason(self):
        return f"{self.exe_name} não encontrado no PATH"

    def available(self):
        """(ok, motivo). Nunca levanta; motivo vazio quando ok."""
        if not self.enabled:
            return False, backends_mod.REASON_DISABLED
        try:
            if not self.executable():
                return False, self.missing_reason()
            until = layer.cooldown_until(self.cooldown_id)
        except Exception:  # estado da camada ilegível não pode derrubar a tela
            return False, "estado da camada ilegível"
        if until:
            return False, f"em pausa até {backends_mod._hhmm(until)}"
        return True, ""

    def key_status(self):
        """Mesmo formato do `keys.key_status` para o `doctor`: login, não chave."""
        return {"configured": bool(self.executable()), "source": "assinatura"}

    def usable_for(self, chat):
        folder = (chat or {}).get("project_dir")
        if not isinstance(folder, str) or not folder.strip() or not Path(folder).is_dir():
            return False, REASON_NO_DIR
        return True, ""

    # ---- montagem

    def project_dir(self, chat):
        ok, reason = self.usable_for(chat)
        if not ok:
            raise ValueError(f"{self.id}: {reason} (project_dir precisa ser uma pasta existente)")
        return Path(chat["project_dir"])

    def mode_of(self, chat):
        mode = (chat or {}).get("mode") or "read"
        if mode not in MODE_FLAGS:
            raise ValueError(f"modo desconhecido: {mode}")
        return mode

    def extra_env(self):
        """Variáveis a somar ao ambiente limpo (a Story 2.3 devolve a URL base do FCC)."""
        return {}

    def environment(self):
        env = runtime._env()
        env.update(self.extra_env())
        return env

    def timeout(self):
        return self.cfg.get("timeout_seconds") or DEFAULT_TIMEOUT

    def probe(self):
        """(ok, mensagem) do `doctor --probe`: 1 chamada real mínima numa pasta vazia."""
        ok, reason = self.available()
        if not ok:
            return False, f"SKIP {reason}"
        with tempfile.TemporaryDirectory(prefix="cockpit-probe-") as folder:
            chat = {"id": "probe", "project_dir": folder, "mode": "read", "cli_session": {}}
            try:
                done = None
                for event in self.send(chat, PROBE_PROMPT):
                    if event["type"] == "done":
                        done = event
            except Unavailable as exc:
                return False, f"FAIL indisponível: {exc}"
            except Exception as exc:  # noqa: BLE001 - o doctor mostra o motivo, sem corpo cru
                return False, f"FAIL {type(exc).__name__}: {str(exc)[:ERROR_MAX]}"
        if done is None or "".join(done["text"].split()).rstrip(".").lower() != "ok":
            return False, "FAIL resposta inesperada"
        return True, f"PASS modelo={done.get('model')}"


# ---------------------------------------------------------------- memória (ai-memory)

MEMORY_SERVER = "ai-memory"
MEMORY_URL = "http://127.0.0.1:49374/mcp"


def _memory_dir():
    return Path(os.environ.get("AI_MEMORY_DATA_DIR")
                or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ai-memory")


def memory_bridge():
    """(exe, url) para a CLI falar com a memória, ou None (memória desligada neste PC).

    Só liga quando o ai-memory está instalado E configurado: existe o token em
    `<pasta do ai-memory>/auth-tokens/default` (nos testes `AI_MEMORY_DATA_DIR` aponta para
    uma pasta vazia, então fica desligada). O token NÃO é lido aqui nem vai para o comando: a
    ponte `ai-memory mcp-bridge` o lê sozinha da pasta de dados. Fica DESLIGADO por padrão
    (custa ~31 mil tokens por chamada): liga-se por backend com `"memory_mcp": true`.
    `AI_COCKPIT_MEMORY_URL` troca a URL do servidor."""
    if not (_memory_dir() / "auth-tokens" / "default").is_file():
        return None
    exe = shutil.which("ai-memory") or str(
        Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / "ai-memory" / "ai-memory.exe")
    if not Path(exe).is_file():
        return None
    return exe, os.environ.get("AI_COCKPIT_MEMORY_URL") or MEMORY_URL


_ARGV_SAFE = re.compile(r"[^\w .,;:()\[\]/_+=@#*?«»·-]")


def one_line_for_argv(text, cap=3000):
    """Texto de instruções em UMA linha segura para ir num argumento do `codex.CMD` (cmd.exe):
    quebra de linha vira ` ; ` e `% ^ & | < > " ' ! $` (e a barra invertida) viram espaço, senão
    o cmd.exe corta o comando ou expande variável. Vazio/None = ""."""
    flat = re.sub(r"\s*[\r\n]+\s*", " ; ", str(text or "").strip())
    flat = _ARGV_SAFE.sub(" ", flat)
    flat = re.sub(r" {2,}", " ", flat).strip()
    return flat[:cap].rstrip()


def codex_hook_trust():
    """Confiança nos hooks que o dono deu no TUI do Codex, como valor de `-c hooks.state=`.

    O Codex só roda hooks com confiança persistida, e guarda essa confiança em
    `[hooks.state]` do `~/.codex/config.toml` (MEDIDO na Story 4.2: com `--ignore-user-config`
    o `exec` não a vê e pula os hooks em silêncio). Em vez de largar o isolamento do
    `--ignore-user-config` (plugins, MCP, `notify`, modelo do dono ficam de fora), repassa-se
    SÓ essa tabela por `-c`. Se o dono mudar o `hooks.json`, o hash deixa de bater e a
    confiança cai sozinha até ele confiar de novo. Sem tabela (ou arquivo ilegível), None."""
    home = os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    try:
        state = tomllib.loads((Path(home) / "config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    items = [f"{json.dumps(key)}={{trusted_hash={json.dumps(value['trusted_hash'])}}}"
             for key, value in state.items()
             if isinstance(value, dict) and isinstance(value.get("trusted_hash"), str)]
    return "{" + ",".join(items) + "}" if items else None


def _short(value, size=DETAIL_MAX):
    return " ".join(str(value).split())[:size]


class ClaudeCodeBackend(CliBackend):
    """Claude Code da assinatura como agente na pasta do projeto."""

    exe_name = "claude"
    session_key = "claude"
    pass_model = True  # o FCC escolhe o modelo sozinho (ver ClaudeCodeFccBackend)
    # O limite é da assinatura, a mesma da produção: pausa na linha "claude" da tabela
    # compartilhada (o que a produção pausa vale aqui e vice-versa).
    cooldown_id = "claude"
    records_quota = True  # o rate_limit_event daqui é da assinatura (o do FCC vem do proxy)

    native_slash = True   # `/nome` vai intacto: a própria CLI expande a skill (chain.py não injeta texto)
    supports_mcp = True  # conectores da conta (a rota FCC não tem: ver ClaudeCodeFccBackend)
    supports_delegate = False  # `delegar` do cockpit pela ponte MCP (só a rota FCC; a assinatura tem o `Agent` nativo)

    def uses_mcp(self, chat):
        """True se este chat liga os conectores da conta (campo `mcp` do chat)."""
        return bool(self.supports_mcp and (chat or {}).get("mcp") is True)

    def mode_flags(self, chat):
        """Flags do modo; com `mcp`, as ferramentas MCP de LEITURA entram no mesmo --allowedTools."""
        flags = list(MODE_FLAGS[self.mode_of(chat)])
        if (chat or {}).get("_no_agent"):  # subagente do cockpit (`delegar`): profundidade 1, sem subagente nativo
            if "--tools" in flags:
                at = flags.index("--tools") + 1
                flags[at] = ",".join(t for t in flags[at].split(",") if t != "Agent")
            else:  # lista explícita, não negra: o `init` do claude também traz Workflow, SendMessage, ListAgents, Cron*, Monitor...
                flags += ["--tools", CLI_SUBAGENT_TOOLS]
        extra = [*(MCP_READ_TOOLS if self.uses_mcp(chat) else []),
                 *([approval_mod.DELEGATE_TOOL_FULL] if (chat or {}).get("_delegate") else [])]
        if not extra:
            return flags
        if "--allowedTools" in flags:
            at = flags.index("--allowedTools") + 1
            flags[at] = ",".join([flags[at], *extra])
            return flags
        return [*flags, "--allowedTools", ",".join(extra)]

    def add_dir_flags(self, chat):
        """`--add-dir` para as pastas acima do repo git do chat que têm `.claude\\commands|skills`:
        o Claude Code não as acha sozinho (spike 8.6, s_adddir: 78 -> 142 comandos)."""
        folder = (chat or {}).get("project_dir")
        if not isinstance(folder, str) or not folder.strip():
            return []
        return [part for extra in skills.claude_add_dirs(folder) for part in ("--add-dir", extra)]

    def approval_setup(self, chat):
        """Em "pode editar pedindo": {url, token} da ponte de permissão deste pedido, ou None nos outros modos.
        Sem servidor do cockpit (ex.: `python -m cockpit chat`) não há tela para o clique: recusa, nunca libera."""
        if self.mode_of(chat) != "ask":
            return None
        url = approval_mod.registry.server_url
        if not url:
            raise RuntimeError("sem tela para pedir permissão: use o cockpit aberto (servidor) ou o modo "
                               "'pode editar sem pedir'")
        return {"url": url, "token": approval_mod.registry.issue_token((chat or {}).get("id"),
                                                                       subagent=(chat or {}).get("_subagent"))}

    def command(self, chat, system=None, approval=None):
        """`chat["_delegate"] = {url, token}` liga a ponte MCP do `delegar` do cockpit (Story 10.4)."""
        exe = self.executable()
        if not exe:
            raise Unavailable("FileNotFoundError")
        cmd = [*exe, "-p"]
        if not self.uses_mcp(chat):
            cmd.append("--strict-mcp-config")
        cmd += ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if self.model and self.pass_model:
            cmd += ["--model", self.model]
        bridge = memory_bridge() if self.cfg.get("memory_mcp", False) else None
        if bridge:  # MCP da memória só nas chamadas do cockpit (nada global em ~/.claude.json)
            cmd += ["--mcp-config", json.dumps({"mcpServers": {MEMORY_SERVER: {
                "type": "stdio", "command": bridge[0],
                "args": ["mcp-bridge", "--server-url", bridge[1]]}}})]
        if approval:  # ponte stdio do cockpit: repassa cada pedido de permissão ao clique do dono
            cmd += ["--mcp-config", json.dumps({"mcpServers": {approval_mod.BRIDGE_SERVER: {
                "type": "stdio", "command": sys.executable, "args": [str(BRIDGE_SCRIPT)],
                "env": {"COCKPIT_APPROVAL_URL": approval["url"], "COCKPIT_APPROVAL_TOKEN": approval["token"]}}}})]
        delegate = (chat or {}).get("_delegate")
        if delegate:  # ponte stdio do `delegar`: repassa as tarefas ao servidor, que roda os subagentes
            cmd += ["--mcp-config", json.dumps({"mcpServers": {approval_mod.DELEGATE_SERVER: {
                "type": "stdio", "command": sys.executable, "args": [str(DELEGATE_BRIDGE_SCRIPT)],
                "env": {"COCKPIT_DELEGATE_URL": delegate["url"], "COCKPIT_DELEGATE_TOKEN": delegate["token"]}}}})]
        cmd += self.mode_flags(chat)
        cmd += self.add_dir_flags(chat)
        session = ((chat or {}).get("cli_session") or {}).get(self.session_key)
        if session:
            cmd += ["--resume", session]
        if system:
            cmd += ["--append-system-prompt", system]
        return cmd

    def send(self, chat, text, system=None):
        cwd = self.project_dir(chat)
        approval = self.approval_setup(chat)
        cmd = self.command(chat, system, approval)
        tag = (chat or {}).get("_run_tag") or (chat or {}).get("id")  # subagente: tag própria, o "Parar" o derruba por ela
        recorder = quota_claude.Recorder() if self.records_quota else None
        parser = _StreamParser(self.id, str(cwd), on_rate_limit=recorder.feed if recorder else None,
                               allow_mcp=self.uses_mcp(chat), chat_id=(chat or {}).get("id"))
        env = self.environment()
        if approval or (chat or {}).get("_delegate"):
            env["MCP_TOOL_TIMEOUT"] = APPROVAL_TOOL_TIMEOUT_MS
        try:
            run = procs.CliRun(cmd, input_text=text, cwd=cwd, env=env,
                               timeout=self.timeout(), tag=tag)
        except FileNotFoundError:
            raise Unavailable("FileNotFoundError") from None
        with run:
            for line in run.lines():
                yield from parser.feed(line)
            yield from parser.close_cards()
            result = parser.finish(run.returncode, run.stderr)
        yield {"type": "done", "text": result["text"], "model": result["model"],
               "usage": result["usage"], "backend": self.id,
               "cli_session": {self.session_key: result["session_id"]}}


class ClaudeCodeFccBackend(ClaudeCodeBackend):
    """Claude Code com modelos GRÁTIS: o mesmo agente, falando com o FCC local (Story 2.3).

    Só muda o ambiente do subprocesso (`extra_env()`): `ANTHROPIC_BASE_URL` aponta para o
    FCC e `ANTHROPIC_AUTH_TOKEN` leva um valor qualquer (o FCC sem `PROXY_AUTH` aceita
    tudo; com ele setado o Claude Code ainda ignora os conectores da conta). Nada em
    `~/.claude` muda e o login da assinatura nem é usado (MEDIDO no spike 0.3, seção 4 e
    10.2: sem `--model`, o FCC troca o nome do modelo pelo que ele sobe configurado).

    Diferenças para o `claude_code` da assinatura:
    - `cooldown_id = "claude_fcc"`: a rota grátis não pausa a assinatura, nem o contrário;
    - `session_key = "claude_fcc"`: a sessão do modelo grátis é outra (o histórico do outro
      modelo não é retomado por engano);
    - `available()` dá `FCC desligado` (cinza) se o proxy não responde, em ≤ 1 s;
    - o modelo mostrado é o que está por trás do FCC, não o rótulo `claude-*` do Claude Code;
    - o `total_cost_usd` do Claude Code é preço de lista estimado no cliente (spike 0.3,
      10.2), então vira `list_cost_usd` como no outro, e não cobrança.
    """

    session_key = "claude_fcc"
    supports_delegate = True   # medido 12/11 (spike 10.4): o `claude` pelo FCC aceita a ponte MCP do `delegar`
    cooldown_id = "claude_fcc"
    supports_mcp = False   # com o token local do FCC o Claude Code ignora os conectores da conta (spike 0.3)
    pass_model = False
    records_quota = False  # o evento de limite vem do proxy, não da assinatura

    def base_url(self):
        return fcc.Settings(self.cfg).base_url

    def extra_env(self):
        return {"ANTHROPIC_BASE_URL": self.base_url(), "ANTHROPIC_AUTH_TOKEN": fcc.LOCAL_TOKEN,
                "DISABLE_AUTOUPDATER": "1"}

    def available(self):
        """(ok, motivo). Nunca levanta; o FCC é sondado só depois de checar o que é local."""
        ok, reason = super().available()
        if not ok and not reason.startswith("em pausa"):
            return ok, reason
        if not fcc.healthy(self.base_url()):
            return False, fcc.REASON_DOWN
        return ok, reason

    def key_status(self):
        return {"configured": bool(self.executable()), "source": "FCC local (sem chave)"}

    def send(self, chat, text, system=None):
        if not fcc.healthy(self.base_url()):
            raise Unavailable(backends_mod.FCC_DOWN)
        try:
            for event in super().send(chat, text, system):
                if event.get("type") == "done" and self.model:
                    event = dict(event, model=self.model)
                yield event
        except Unavailable:
            raise
        except Exception:
            # o proxy caiu no meio do pedido: o motivo é ele, e `available()` já o mostra
            if not fcc.healthy(self.base_url()):
                raise Unavailable(backends_mod.FCC_DOWN) from None
            raise


class _StreamParser:
    """Lê o stream-json do Claude Code linha a linha (formato medido: spike 0.1 e o
    teste com `--include-partial-messages` da Story 2.1)."""

    def __init__(self, backend_id, cwd, on_rate_limit=None, allow_mcp=False, chat_id=None):
        self.allow_mcp = allow_mcp  # chat com `mcp: true`: os conectores da conta são esperados
        self.backend_id = backend_id
        self.chat_id = chat_id
        self.subagents = _Subagents(backend_id, chat_id)
        self.on_rate_limit = on_rate_limit  # recebe cada `rate_limit_info` (Story 3.2)
        self.cwd = cwd
        self.session_id = None
        self.model = None
        self.result = None
        self.rate_status = None
        self.noise = []          # linhas que não são JSON (só para o motivo do erro)
        self.streamed = set()    # ids de mensagem cujo texto já saiu em pedaços
        self.current_id = None
        self.spoke_id = None     # id da última mensagem que emitiu texto
        self.spoke = False

    def _text(self, message_id, text):
        """`delta` do texto; entre mensagens (voltas depois de ferramenta) separa com linha em branco."""
        if not text:
            return
        if self.spoke and message_id != self.spoke_id:
            yield {"type": "delta", "text": "\n\n"}
        self.spoke, self.spoke_id = True, message_id
        yield {"type": "delta", "text": text}

    def feed(self, line):
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            if len(self.noise) < 20:
                self.noise.append(line)
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._init(event)
        elif kind == "system":
            yield from self.subagents.system(event)
        elif kind == "stream_event":
            if not event.get("parent_tool_use_id"):  # texto parcial só do agente principal (spike 10.3: todos são)
                yield from self._partial(event.get("event") or {})
        elif kind == "assistant":
            yield from self._assistant(event.get("message") or {}, event.get("parent_tool_use_id"))
        elif kind == "user":
            yield from self.subagents.user(event)
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info")
            if isinstance(info, dict):
                self.rate_status = info.get("status")
                if self.on_rate_limit:
                    self.on_rate_limit(info)
        elif kind == "result":
            self.result = event
            self.session_id = event.get("session_id") or self.session_id

    def _init(self, event):
        self.session_id = event.get("session_id") or self.session_id
        self.model = event.get("model") or self.model
        servers = [s for s in (event.get("mcp_servers") or [])
                   if not (isinstance(s, dict) and s.get("name") in (MEMORY_SERVER, approval_mod.BRIDGE_SERVER,
                                                                  approval_mod.DELEGATE_SERVER))]
        if servers and not self.allow_mcp:  # spike 2.2: --strict-mcp-config deixa [] (só a memória, pedida por nós, pode vir)
            raise RuntimeError("sessão recusada: o Claude Code carregou conectores MCP "
                               "apesar de --strict-mcp-config")

    def _partial(self, inner):
        kind = inner.get("type")
        if kind == "message_start":
            self.current_id = (inner.get("message") or {}).get("id")
        elif kind == "content_block_delta":
            delta = inner.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self.streamed.add(self.current_id)
                yield from self._text(self.current_id, delta["text"])

    def _assistant(self, message, parent=None):
        if parent:
            # mensagem de SUBAGENTE: vira passo do cartão dele; nunca texto da resposta nem o modelo do chat
            yield from self.subagents.message(parent, message)
            return
        message_id = message.get("id")
        self.model = message.get("model") or self.model
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and message_id not in self.streamed:
                yield from self._text(message_id, block.get("text") or "")
            elif block.get("type") == "tool_use":
                if block.get("name") in SUBAGENT_TOOLS:
                    yield from self.subagents.agent_call(block)  # nasce um cartão, não um passo de ferramenta
                else:
                    self.subagents.note_main_tool(block)
                    yield self._tool(block)

    def close_cards(self):
        """O processo acabou: cartão que ficou "rodando" sem aviso de fim vira "parado"."""
        yield from self.subagents.close("terminou sem avisar o fim deste subagente")

    def _tool(self, block):
        args = block.get("input") if isinstance(block.get("input"), dict) else {}
        target = args.get("file_path") or args.get("path") or args.get("notebook_path")
        detail = args.get("command") or args.get("pattern") or args.get("description")
        return {"type": "tool", "name": block.get("name") or "?", "file": target,
                "detail": _short(detail) if detail else None}

    def finish(self, returncode, stderr):
        """Fecha a conversa: dict {text, model, usage, session_id} ou levanta a falha
        certa (`Unavailable` = trocar de backend; outro erro = parar)."""
        result = self.result
        if result is None:
            detail = _short(stderr or " ".join(self.noise), ERROR_MAX)
            if returncode and (runtime.availability_error(detail)):
                raise Unavailable("provider_unavailable")
            raise RuntimeError(f"{self.backend_id} terminou sem resultado (exit={returncode})"
                               + (f": {detail}" if detail else ""))
        text = result.get("result") if isinstance(result.get("result"), str) else ""
        failed = bool(result.get("is_error")) or bool(returncode)
        if runtime._CLI_LIMIT_REPLY.match(text.strip()):
            raise Unavailable("quota")
        if failed:
            blob = f"{text}\n{stderr}"
            if self.rate_status == "rejected" or runtime.availability_error(blob):
                raise Unavailable("quota" if self.rate_status == "rejected"
                                  else "provider_unavailable")
            raise RuntimeError(f"{self.backend_id}: " + (_short(text or stderr, ERROR_MAX)
                                                          or f"falhou (exit={returncode})"))
        return {"text": text, "model": self.model, "usage": _usage(result),
                "session_id": self.session_id}


# ---------------------------------------------------------------- subagentes (Épico 10, Story 10.3)

SUBAGENT_TOOLS = frozenset({"Agent", "Task"})   # `tool_use.name` = Agent; o `init` ainda lista o nome antigo, Task
SUBAGENT_STEPS_MAX = 40
SUBAGENT_STEP_CHARS = 160
SUBAGENT_TITLE_CHARS = 120
SUBAGENT_TEXT_CHARS = 8000
SUBAGENT_STOPPED_STATUSES = frozenset({"killed", "stopped", "cancelled", "canceled", "aborted"})
_TOOLS_USED_TAG = re.compile(r"<tools-used-before-summary>.*?</tools-used-before-summary>\s*", re.S)
_USAGE_TAG = re.compile(r"<usage>.*?</usage>\s*", re.S)


def subagent_state(status):
    """Estado do cartão a partir do `status` do Claude Code: completed -> done; parada/kill -> stopped; o resto
    (failed, error e qualquer valor que ainda não vimos) -> failed. Só `completed` foi medido (spike 10.3)."""
    status = str(status or "").strip().lower()
    if status == "completed":
        return "done"
    return "stopped" if status in SUBAGENT_STOPPED_STATUSES else "failed"


def _step_label(name, args):
    """"Write c.txt", "Bash echo ok": o nome da ferramenta + o alvo curto."""
    target = args.get("file_path") or args.get("path") or args.get("notebook_path")
    shown = re.split(r"[\\/]", str(target).rstrip("\\/"))[-1] if target else ""
    detail = args.get("command") or args.get("pattern") or args.get("description") or args.get("url") or ""
    return _short(f"{name or 'ferramenta'} {shown or detail}".strip(), SUBAGENT_STEP_CHARS)


def _text_blocks(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content
                         if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def _strip_handback(text):
    """Tira do resultado do `Agent` o que o Claude Code põe em volta do relatório: a lista de ferramentas, o
    `<usage>` e o aviso "[Subagent hand-back]" (primeiro parágrafo). Melhor esforço: o texto limpo normalmente
    vem pronto em `tool_use_result.content` (ver `_report_text`) e é esse que vale."""
    text = _USAGE_TAG.sub("", _TOOLS_USED_TAG.sub("", text))
    marker = text.find("[Subagent hand-back]")
    if marker >= 0:
        end = text.find("\n\n", marker)
        text = text[:marker] + (text[end:] if end >= 0 else "")
    return text.strip()


def _report_text(event, block):
    """Relatório final do subagente a partir do `tool_result` do pai: os blocos de `tool_use_result.content`
    (menos a lista de ferramentas), ou o `content` do próprio `tool_result` sem a moldura."""
    result = event.get("tool_use_result")
    blocks = result.get("content") if isinstance(result, dict) else None
    if isinstance(blocks, list):
        parts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str) and not b["text"].lstrip().startswith("<tools-used-before-summary>")]
        text = "\n".join(parts).strip()
        if text:
            return text
    return _strip_handback(_text_blocks(block.get("content")))


class _Subagents:
    """Agrupa o stream do Claude Code por subagente e devolve os eventos `subagent` (contrato do Épico 10, §6):

        {"type": "subagent", "id", "parent", "title", "backend", "model", "state": running|done|failed|stopped,
         "step", "since", "steps": [{"label", "ok"}], "text"?, "reason"?, "elapsed_ms"?, "background"?}

    Cada evento é o RETRATO inteiro do cartão (a tela troca o cartão pelo `id`; quem perdeu um evento não perde
    estado). O `id` é o `tool_use_id` da chamada da ferramenta `Agent` = o `parent_tool_use_id` das mensagens do
    subagente = o `tool_use_id` dos `system/task_*` (spike 10.3, §3). `parent` só é preenchido se um subagente
    abre outro (profundidade 2, não medida). Retrato igual ao anterior não é repetido."""

    def __init__(self, backend_id, chat_id=None, clock=time.time, registry=None):
        self.backend_id = backend_id
        self.chat_id = chat_id
        self.clock = clock
        self.registry = registry or approval_mod.registry
        self.cards = {}        # id -> card
        self.task_cards = {}   # task_id -> id (permission_denied e task_updated só trazem o task_id)

    # ---- retrato

    def _new(self, card_id, parent=None):
        card = {"id": card_id, "parent": parent, "title": "subagente", "model": None, "state": "running",
                "step": "", "since": self.clock(), "steps": [], "text": "", "reason": "", "elapsed_ms": None,
                "background": False, "last": None}
        self.cards[card_id] = card
        return card

    def _emit(self, card):
        event = {"type": "subagent", "id": card["id"], "parent": card["parent"], "title": card["title"],
                 "backend": self.backend_id, "model": card["model"], "state": card["state"], "step": card["step"],
                 "since": card["since"], "steps": [{"label": label, "ok": ok} for _, label, ok in card["steps"]]}
        if card["text"]:
            event["text"] = card["text"]
        if card["reason"]:
            event["reason"] = card["reason"]
        if card["elapsed_ms"] is not None:
            event["elapsed_ms"] = card["elapsed_ms"]
        if card["background"]:
            event["background"] = True
        snapshot = json.dumps(event, sort_keys=True)
        if snapshot == card["last"]:
            return []
        card["last"] = snapshot
        return [event]

    def _title(self, card, description, prompt=None):
        text = _short(description or "", SUBAGENT_TITLE_CHARS) or _short(prompt or "", 60)
        if text:
            card["title"] = text

    def _add_step(self, card, step_id, label):
        if any(sid == step_id for sid, _, _ in card["steps"]):
            return
        card["steps"].append((step_id, label, None))
        del card["steps"][:-SUBAGENT_STEPS_MAX]
        card["step"] = label

    def _mark_step(self, card, step_id, ok):
        card["steps"] = [(sid, label, ok if sid == step_id else mark) for sid, label, mark in card["steps"]]

    def _finish(self, card, state, text=None, reason=None, elapsed_ms=None):
        if card["state"] == "running":
            card["state"] = state
            if reason:
                card["reason"] = _short(reason, 300)
            card["elapsed_ms"] = elapsed_ms if elapsed_ms is not None else int((self.clock() - card["since"]) * 1000)
        elif elapsed_ms is not None and card["elapsed_ms"] is None:
            card["elapsed_ms"] = elapsed_ms
        if text:  # o texto final pode chegar depois do aviso de fim (tool_result do pai): vale o mais completo
            card["text"] = text.strip()[:SUBAGENT_TEXT_CHARS]
        return self._emit(card)

    # ---- eventos do stream

    def note_main_tool(self, block):
        """Ferramenta do agente principal: a ponte de permissão precisa saber que NÃO é de subagente."""
        if self.chat_id:
            self.registry.note_tool(self.chat_id, block.get("id"), None)

    def agent_call(self, block, parent=None):
        """`tool_use` da ferramenta `Agent` (do agente principal, ou de um subagente = aninhado): nasce o cartão."""
        card_id = block.get("id")
        if not isinstance(card_id, str) or not card_id:
            return []
        args = block.get("input") if isinstance(block.get("input"), dict) else {}
        card = self.cards.get(card_id) or self._new(card_id, parent)
        self._title(card, args.get("description"), args.get("prompt"))
        card["background"] = card["background"] or args.get("run_in_background") is True
        if self.chat_id and parent is None:
            self.note_main_tool(block)
        return self._emit(card)

    def message(self, parent, message):
        """`assistant` com `parent_tool_use_id`: o modelo do subagente e as ferramentas que ele chama (passos)."""
        card = self.cards.get(parent)
        if card is None:  # mensagem de um subagente que ainda não vimos nascer: cria o cartão com o que sabe
            card = self._new(parent)
        if message.get("model"):
            card["model"] = message["model"]
        out = []
        for block in message.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use" or not isinstance(block.get("id"), str):
                continue
            if self.chat_id:
                self.registry.note_tool(self.chat_id, block["id"], {"id": card["id"], "title": card["title"]})
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("name") in SUBAGENT_TOOLS:
                out += self.agent_call(block, parent=parent)
            self._add_step(card, block["id"], _step_label(block.get("name"), args))
        return out + self._emit(card)

    def user(self, event):
        """`user`: resultado de ferramenta. Do subagente = passo concluído/falho; do agente principal para uma
        chamada de `Agent` = o relatório final (ou o "launched" do segundo plano, que NÃO é o fim)."""
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        parent = event.get("parent_tool_use_id")
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            use_id = block.get("tool_use_id")
            if use_id in self.cards:
                yield from self._agent_result(self.cards[use_id], event, block)
            elif parent in self.cards:
                card = self.cards[parent]
                self._mark_step(card, use_id, not bool(block.get("is_error")))
                yield from self._emit(card)

    def _agent_result(self, card, event, block):
        result = event.get("tool_use_result") if isinstance(event.get("tool_use_result"), dict) else {}
        if result.get("resolvedModel") and not card["model"]:
            card["model"] = result["resolvedModel"]
        text = _report_text(event, block)
        launched = result.get("isAsync") is True or result.get("status") == "async_launched" or (
            not result and card["background"] and text.startswith("Async agent launched"))
        if launched and not block.get("is_error"):
            return  # segundo plano: este resultado só avisa que partiu; o fim vem em `task_notification`
        ms = result.get("totalDurationMs")
        ms = ms if isinstance(ms, int) and not isinstance(ms, bool) and ms >= 0 else None
        if block.get("is_error"):
            yield from self._finish(card, "failed", text=text, reason=text or "o subagente falhou", elapsed_ms=ms)
            return
        state = subagent_state(result.get("status") or "completed")
        yield from self._finish(card, state, text=text, elapsed_ms=ms,
                                reason=None if state == "done" else f"status: {result.get('status')}")

    def system(self, event):
        """`system/task_started | task_progress | task_notification | task_updated | permission_denied`."""
        kind = event.get("subtype")
        card = (self.cards.get(event.get("tool_use_id"))
                or self.cards.get(self.task_cards.get(event.get("task_id") or event.get("agent_id"))))
        if kind == "task_started":
            if not isinstance(event.get("tool_use_id"), str):
                return
            card = card or self._new(event["tool_use_id"])
            if event.get("task_id"):
                self.task_cards[event["task_id"]] = card["id"]
            self._title(card, event.get("description"), event.get("prompt"))
            card["background"] = card["background"] or event.get("is_backgrounded") is True
            yield from self._emit(card)
        elif card is None:
            return
        elif kind == "task_progress":
            if event.get("task_id"):
                self.task_cards.setdefault(event["task_id"], card["id"])
            if event.get("description"):
                card["step"] = _short(event["description"], SUBAGENT_STEP_CHARS)
            yield from self._emit(card)
        elif kind == "task_notification":
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            ms = usage.get("duration_ms")
            ms = ms if isinstance(ms, int) and not isinstance(ms, bool) and ms >= 0 else None
            state = subagent_state(event.get("status"))
            summary = event.get("summary") if isinstance(event.get("summary"), str) else ""
            reason = None if state == "done" else (f"status: {event.get('status')}" if state == "failed" else "parado")
            yield from self._finish(card, state, text=summary if not card["text"] else None, reason=reason,
                                    elapsed_ms=ms)
        elif kind == "task_updated":
            status = (event.get("patch") or {}).get("status") if isinstance(event.get("patch"), dict) else None
            if status and str(status).lower() != "completed" and subagent_state(status) != "done":
                state = subagent_state(status)
                yield from self._finish(card, state, reason=f"status: {status}" if state == "failed" else "parado")
        elif kind == "permission_denied":  # `agent_id` = task_id do subagente dono
            tool_id = event.get("tool_use_id") or ""
            self._add_step(card, tool_id, _short(f"negado: {event.get('tool_name') or 'ferramenta'}", SUBAGENT_STEP_CHARS))
            self._mark_step(card, tool_id, False)
            yield from self._emit(card)

    def close(self, reason):
        """Fim do processo: o que ainda roda vira "parado"."""
        for card in list(self.cards.values()):
            if card["state"] == "running":
                yield from self._finish(card, "stopped", reason=reason)


def _usage(result):
    """Tokens que entraram = entrada nova + cache criado + cache lido (a assinatura
    quase sempre responde pelo cache)."""
    raw = result.get("usage") if isinstance(result.get("usage"), dict) else {}

    def num(key):
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    usage = {"input_tokens": num("input_tokens") + num("cache_creation_input_tokens")
             + num("cache_read_input_tokens"),
             "output_tokens": num("output_tokens")}
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        usage["list_cost_usd"] = cost  # custo de lista; em assinatura não é cobrança
    return usage


# ---------------------------------------------------------------- Codex

# "-Command '<script>'" do PowerShell com que o Codex embrulha cada comando no Windows
_POWERSHELL_COMMAND = re.compile(r"-Command\s+(.+)$", re.S)
_LIMIT_WORDS = re.compile(r"usage limit|hit your (?:[\w-]+ )?limit|rate.?limit|quota", re.I)


class CodexBackend(CliBackend):
    """Codex do ChatGPT (assinatura) como agente na pasta do projeto."""

    exe_name = "codex"
    session_key = "codex"
    can_ask = False  # ver mode_of
    # Mesma assinatura do degrau `codex` da produção: pausa na linha "codex" compartilhada.
    cooldown_id = "codex"

    def executable(self):
        """O app da Microsoft Store traz o `codex.exe` numa pasta com a versão no nome e fora
        do PATH (spike 0.2): a descoberta é a da produção (`runtime.codex_exe()`)."""
        found = runtime.codex_exe()
        if Path(found).is_file() or shutil.which(found):
            return [found]
        return None

    def missing_reason(self):
        return REASON_NO_CODEX

    def mode_of(self, chat):
        """Codex não pede permissão (decisão do Épico 09, §5.4): o `exec` não pergunta e o `app-server` (que
        pergunta) não tem `--ignore-user-config`, então carregaria a config pessoal do dono. Recusa clara
        em vez de fingir que pede ou de liberar tudo."""
        if ((chat or {}).get("mode") or "read") == "ask":
            raise RuntimeError(CODEX_NO_ASK)
        return super().mode_of(chat)

    def command(self, chat, system=None):
        exe = self.executable()
        if not exe:
            raise Unavailable("FileNotFoundError")
        session = ((chat or {}).get("cli_session") or {}).get(self.session_key)
        cmd = [*exe, "exec"]
        if session:
            cmd.append("resume")
        # forced_login_method="chatgpt": nunca cobra chave de API (igual ao ai_fallback);
        # as chaves também saem do ambiente (`runtime._env()`).
        cmd += ["--json", "--skip-git-repo-check", "--ignore-user-config",
                "-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"']
        if os.name == "nt":
            cmd += ["-c", 'windows.sandbox="%s"' % (self.cfg.get("windows_sandbox") or "elevated")]
        cmd += ["-c", 'sandbox_mode="%s"' % SANDBOX_MODES[self.mode_of(chat)]]
        trust = codex_hook_trust()
        if trust:  # hooks globais (ai-memory) só rodam no exec com a confiança do dono
            cmd += ["-c", "hooks.state=" + trust]
        bridge = memory_bridge() if self.cfg.get("memory_mcp", False) else None
        if bridge:  # literal TOML ('...'): o caminho do Windows não precisa de escape
            cmd += ["-c", f"mcp_servers.{MEMORY_SERVER}.command='{bridge[0]}'",
                    "-c", f'mcp_servers.{MEMORY_SERVER}.args=["mcp-bridge","--server-url","{bridge[1]}"]']
        instructions = one_line_for_argv(system)
        if instructions:  # instruções fora do prompt: o hook de memória grava só o que o dono digitou
            cmd += ["-c", f"developer_instructions='{instructions}'"]
        if self.model:
            cmd += ["-m", self.model]
        if self.cfg.get("reasoning_effort"):
            cmd += ["-c", 'model_reasoning_effort="%s"' % self.cfg["reasoning_effort"]]
        if session:
            cmd.append(session)
        cmd.append("-")  # o prompt vem do stdin
        return cmd

    def send(self, chat, text, system=None):
        # Caminho canônico: com o nome curto do Windows (`ADMINI~1`) o sandbox do Codex
        # não reconhece a pasta como a área gravável (medido na Story 2.2).
        cwd = self.project_dir(chat).resolve()
        cmd = self.command(chat, system)
        # O `exec` não tem flag de system prompt: as instruções vão em `-c developer_instructions`
        # (medido 10/11), NÃO na frente da mensagem: o hook do ai-memory grava o prompt como o
        # dono o digitou, e é ele que vira título e pendência da sessão.
        prompt = text
        parser = _CodexParser(self.id)
        try:
            run = procs.CliRun(cmd, input_text=prompt, cwd=cwd, env=self.environment(),
                               timeout=self.timeout(), tag=(chat or {}).get("_run_tag") or (chat or {}).get("id"))
        except FileNotFoundError:
            raise Unavailable("FileNotFoundError") from None
        with run:
            for line in run.lines():
                yield from parser.feed(line)
            result = parser.finish(run.returncode, run.stderr)
        yield {"type": "done", "text": result["text"], "model": self.answered_model(result["session_id"]),
               "usage": result["usage"], "backend": self.id,
               "cli_session": {self.session_key: result["session_id"]}}

    def answered_model(self, session_id):
        """O modelo que RESPONDEU: o stream do Codex não diz, mas o arquivo da sessão grava o `turn_context`
        de cada volta (medido na 10.1). Sem o arquivo, vale o pedido (`-m`)."""
        from . import models  # import tardio: models importa este módulo
        used = models.codex_session_models(session_id) if session_id else []
        return used[-1] if used else self.model


class _CodexParser:
    """Lê o `exec --json` do Codex linha a linha. Eventos medidos (spike 0.2 e Story 2.2):
    `thread.started` (thread_id), `turn.started`, `item.started`/`item.completed` com
    `item.type` = `agent_message` | `command_execution`, `turn.completed` (usage). Falhas
    chegam como `error` / `turn.failed`. Não há streaming parcial: cada `agent_message` vem
    inteira."""

    def __init__(self, backend_id):
        self.backend_id = backend_id
        self.session_id = None
        self.messages = []
        self.usage = None
        self.failure = None      # texto da última falha avisada pelo próprio Codex
        self.failed = False      # `turn.failed`: o turno acabou mal (um `error` solto pode ser só aviso)
        self.noise = []          # linhas que não são JSON (só para o motivo do erro)

    def feed(self, line):
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            if len(self.noise) < 20:
                self.noise.append(line)
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if kind == "thread.started":
            self.session_id = event.get("thread_id") or self.session_id
        elif kind == "item.started" and item.get("type") == "command_execution":
            yield self._command(item)
        elif kind == "item.completed":
            yield from self._item(item)
        elif kind == "turn.completed":
            self.usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        elif kind == "turn.failed":
            self.failed = True
            error = event.get("error")
            self.failure = (error.get("message") if isinstance(error, dict) else error) or "turn.failed"
        elif kind == "error":
            self.failure = event.get("message") or "error"

    def _command(self, item):
        command = str(item.get("command") or "")
        wrapped = _POWERSHELL_COMMAND.search(command)
        if wrapped:
            command = wrapped.group(1).strip().strip("\"'")
        return {"type": "tool", "name": "command", "file": None,
                "detail": _short(command) if command else None}

    def _item(self, item):
        kind = item.get("type")
        if kind == "agent_message" and isinstance(item.get("text"), str) and item["text"]:
            yield {"type": "delta", "text": ("\n\n" if self.messages else "") + item["text"]}
            self.messages.append(item["text"])
        elif kind == "file_change":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            for change in changes:
                if isinstance(change, dict):
                    yield {"type": "tool", "name": "file_change", "file": change.get("path"),
                           "detail": change.get("kind")}

    def finish(self, returncode, stderr):
        """Fecha a conversa: dict {text, usage, session_id} ou levanta a falha certa
        (`Unavailable` = trocar de backend; outro erro = parar)."""
        text = "\n\n".join(self.messages)
        if self.usage is None or self.failed or returncode:
            detail = _short(self.failure or stderr or " ".join(self.noise), ERROR_MAX)
            blob = f"{self.failure or ''}\n{stderr}\n{' '.join(self.noise)}"
            if runtime._CLI_LIMIT_REPLY.match(blob.strip()) or _LIMIT_WORDS.search(blob):
                raise Unavailable("quota")
            if runtime.availability_error(blob):
                raise Unavailable("provider_unavailable")
            raise RuntimeError(f"{self.backend_id} terminou sem resultado (exit={returncode})"
                               + (f": {detail}" if detail else ""))
        if runtime._CLI_LIMIT_REPLY.match(text.strip()):
            raise Unavailable("quota")
        if not text.strip():
            raise RuntimeError(f"{self.backend_id}: resposta em branco")
        return {"text": text, "usage": _codex_usage(self.usage), "session_id": self.session_id}


def _codex_usage(raw):
    """`input_tokens` do Codex já inclui o que veio do cache (medido: 24965 com 13696 em cache)."""
    def num(key):
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    return {"input_tokens": num("input_tokens"), "output_tokens": num("output_tokens")}


CLI_CLASSES = {"claude_code": ClaudeCodeBackend, "claude_code_fcc": ClaudeCodeFccBackend,
               "codex": CodexBackend}


def make(backend_id, cfg):
    """Backend de CLI para `backend_id`; ValueError se o id não tem implementação."""
    cls = CLI_CLASSES.get(backend_id)
    if cls is None:
        raise ValueError(f"backend '{backend_id}' (cli) sem implementação")
    return cls(backend_id, cfg)

