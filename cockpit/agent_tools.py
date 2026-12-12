"""Ferramentas de arquivo e comando para os backends HTTP (Épico 09, Story 9.6).

Gemini, Groq, Claude API, OpenAI API (e qualquer HTTP com `tools: true`) só conversam por
`chat_route`; aqui eles ganham o mesmo que o Claude Code tem em "pode editar": ler, listar,
buscar, criar, editar, mover/renomear, apagar (Lixeira) e rodar comandos na pasta do chat.

- `Session` guarda a pasta, o modo e o gancho de aprovação; `Session.execute(nome, args)` roda
  UMA ferramenta e devolve um `Outcome` (texto para o modelo, evento `tool` para a tela, linha de
  resumo para a troca de backend). Erro nunca é exceção: vira texto "ERRO: ..." devolvido ao modelo.
- `run_loop` é o laço: chama o modelo com as ferramentas, executa o que ele pedir, devolve os
  resultados, até ele responder em texto ou bater o teto de voltas (padrão 25). Eventos que ele
  emite: `tool` (mesmo formato dos passos do Claude Code: name/file/detail, ver `cli_backends`),
  `delta`, `done`; cada `tool` leva também `summary` (só para a cadeia, não vai à tela).
- Travas = as de `files.py` (reusadas, não copiadas): presa na pasta do chat, sem raiz de disco,
  sem `~\\.secrets`, arquivo com chave conhecida só mascarado (e por isso sem escrita).
- Aprovação: TODA escrita, renomeação, exclusão e comando passa por UM gancho,
  `approve(action, target, detail, diff) -> "allow" | "allow_always" | "deny"` (Story 9.7 troca o
  gancho; o padrão libera). Leitura nunca pede. Negar volta ao modelo como "o dono negou".
- "Parar": o servidor chama `cancel(chat_id)` junto com `procs.kill_tag`; o laço para antes da
  próxima chamada ao modelo ou ferramenta, e o comando em andamento morre pela árvore (Job Object
  do `procs.CliRun`, só pelo PID dele).
"""
import base64
import collections
import contextlib
import difflib
import fnmatch
import json
import math
import os
import re
import shutil
import threading
import time
from pathlib import Path

from . import file_actions, files, keys, procs
from . import backends as backends_mod
from .logsetup import get_logger

log = get_logger("agent_tools")

# ---- limites (config["agent"] pode mudar; valor inválido volta ao padrão)
DEFAULT_MAX_TURNS = 25
DEFAULT_COMMAND_TIMEOUT = 120
DEFAULT_MAX_MESSAGE_SECONDS = 900  # teto de tempo por mensagem no laço HTTP (Épico 10, decisão 5.8): 15 min
DEFAULT_SUBAGENTS_PARALLEL = 4       # subagentes (`delegar`) rodando ao mesmo tempo (Épico 10, decisão 5.6)
DEFAULT_SUBAGENTS_PER_MESSAGE = 8   # e no total por mensagem
DEFAULT_MODEL_TIMEOUT = 120        # prazo da chamada ao modelo quando o backend não define `timeout`
MAX_COMMAND_TIMEOUT = 600
DEFAULT_COMMAND_OUTPUT = 8000
DEFAULT_RESULT_CHARS = 12000      # teto do resultado de leitura/lista/busca devolvido ao modelo
MAX_COMMAND_CHARS = 6000          # o PowerShell recebe o comando em base64 na linha de comando
LIST_MAX = 300
SEARCH_MAX_MATCHES = 60
SEARCH_MAX_FILES = 5000
SEARCH_LINE_CHARS = 200
SHRUNK_CHARS = 300
SHRINK_NOTE = "\n[… resultado cortado para caber no limite do provedor; releia com inicio/limite]"
DETAIL_CHARS = 200
DIFF_CHARS = 6000
SUMMARY_KEEP = 40

READ_TOOLS = ("ler_arquivo", "listar_pasta", "buscar_texto")
WRITE_TOOLS = ("escrever_arquivo", "editar_trecho", "mover_renomear", "apagar", "executar_comando")
DELEGATE_TOOL = "delegar"
ALLOW_ANSWERS = ("allow", "allow_always")
DENIED = "ERRO: o dono negou esta ação; não a repita sem ele pedir. Diga o que não foi feito."
NO_CLAIM_WARNING = ("[aviso do cockpit: nenhuma ferramenta de escrita ou comando foi executada nesta resposta; "
                    "nada foi criado, alterado, apagado nem executado]")


class MessageClock:
    """Relógio da MENSAGEM (decisão 5.8): um só para todos os backends da cadeia e para os subagentes (`delegar`,
    que rodam em threads). `started` = quando a mensagem começou; a espera pela aprovação do dono não conta:
    `paused()` congela o relógio enquanto QUALQUER thread espera (esperas que se sobrepõem contam uma vez só)."""

    def __init__(self, seconds, started=None):
        self.seconds = seconds
        self.deadline = (time.monotonic() if started is None else started) + seconds
        self._lock = threading.Lock()
        self._pauses = 0
        self._paused_at = None

    def remaining(self):
        with self._lock:
            now = self._paused_at if self._pauses else time.monotonic()
            return self.deadline - now

    def pause_for(self, waited):
        with self._lock:
            self.deadline += max(0.0, waited)

    @contextlib.contextmanager
    def paused(self):
        with self._lock:
            if self._pauses == 0:
                self._paused_at = time.monotonic()
            self._pauses += 1
        try:
            yield
        finally:
            with self._lock:
                self._pauses -= 1
                if self._pauses == 0:
                    self.deadline += time.monotonic() - self._paused_at
                    self._paused_at = None

    def expired(self):
        return self.remaining() <= 0

    def stop_text(self, steps, partial=""):
        text = (f"Parei: passou de {_limit_label(self.seconds)} nesta mensagem. "
                "O que já foi feito:" + chr(10) + _summary_text(steps))
        if partial.strip():
            text += chr(10) + "Último texto do modelo:" + chr(10) + partial.strip()
        return text + chr(10) + "Peça de novo para eu continuar a partir daí."


class Cancelled(RuntimeError):
    """O dono apertou "Parar"; o laço termina sem chamar mais nada."""


class RecycleError(OSError):
    """A Lixeira não aceitou o arquivo (nada foi apagado)."""


def _s(name, description, properties, required):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}


_STR = {"type": "string"}
_INT = {"type": "integer"}
# Compactos de propósito: Groq tem 8000 TPM e as definições vão a cada volta (spike 9.6 sec. 2.1).
TOOL_SPECS = {
    "ler_arquivo": _s("ler_arquivo", "Lê um arquivo de texto da pasta do projeto.",
                      {"caminho": _STR, "inicio": {**_INT, "description": "primeira linha (1)"},
                       "limite": {**_INT, "description": "máximo de linhas"}}, ["caminho"]),
    "listar_pasta": _s("listar_pasta", "Lista os arquivos e subpastas de uma pasta (vazio = raiz do projeto).",
                       {"caminho": _STR}, []),
    "buscar_texto": _s("buscar_texto", "Busca um texto (sem diferenciar maiúsculas) nos arquivos do projeto.",
                       {"texto": _STR, "caminho": _STR, "arquivos": {**_STR, "description": "filtro, ex.: *.py"}},
                       ["texto"]),
    "escrever_arquivo": _s("escrever_arquivo", "Cria um arquivo (ou substitui o conteúdo inteiro). Cria as pastas que faltam.",
                           {"caminho": _STR, "conteudo": _STR}, ["caminho", "conteudo"]),
    "editar_trecho": _s("editar_trecho", "Troca um trecho EXATO de um arquivo por outro. O trecho precisa ser único.",
                        {"caminho": _STR, "antigo": _STR, "novo": _STR,
                         "todas": {"type": "boolean", "description": "trocar todas as ocorrências"}},
                        ["caminho", "antigo", "novo"]),
    "mover_renomear": _s("mover_renomear", "Move ou renomeia um arquivo ou pasta (o destino não pode existir).",
                         {"de": _STR, "para": _STR}, ["de", "para"]),
    "apagar": _s("apagar", "Manda um arquivo ou pasta para a Lixeira (nunca apaga de vez).",
                 {"caminho": _STR}, ["caminho"]),
    "executar_comando": _s("executar_comando",
                           "Roda um comando do PowerShell na pasta do projeto (sem entrada interativa).",
                           {"comando": _STR, "tempo": {**_INT, "description": "segundos (padrão 120, máx. 600)"}},
                           ["comando"]),
}

# `delegar` (decisão 5.6) só entra no esquema do backend que recebe um `delegator` (nunca no do subagente: profundidade 1).
DELEGATE_SPEC = _s(DELEGATE_TOOL,
                   "Entrega tarefas independentes a subagentes que rodam em paralelo na mesma pasta; devolve o texto final de cada um.",
                   {"tarefas": {"type": "array", "description": "cada item = um subagente",
                                "items": {"type": "object",
                                          "properties": {"titulo": _STR,
                                                         "instrucao": {**_STR, "description": "tarefa completa (ele não vê esta conversa)"},
                                                         "nivel": {**_STR, "description": "simples|dia|parrudo|inteligente (padrão: o do chat)"},
                                                         "backend": {**_STR, "description": "id do backend (padrão: a cadeia do chat)"}},
                                          "required": ["titulo", "instrucao"]}}},
                   ["tarefas"])


# ---------------------------------------------------------------- configuração

def settings(config=None):
    """Limites efetivos: `config["agent"]` (opcional) com valor inválido caindo no padrão."""
    block = (config or {}).get("agent")
    block = block if isinstance(block, dict) else {}

    def number(key, default, low, high):
        value = block.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            return default
        return value

    return {"max_turns": number("max_turns", DEFAULT_MAX_TURNS, 1, 200),
            "command_timeout": number("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT, 1, MAX_COMMAND_TIMEOUT),
            "command_output": number("command_output_chars", DEFAULT_COMMAND_OUTPUT, 500, 100000),
            "result_chars": number("result_chars", DEFAULT_RESULT_CHARS, 1000, 100000),
            "max_message_seconds": number("max_message_seconds", DEFAULT_MAX_MESSAGE_SECONDS, 1, 86400),
            "subagents_parallel": number("subagents_parallel", DEFAULT_SUBAGENTS_PARALLEL, 1, 16),
            "subagents_per_message": number("subagents_per_message", DEFAULT_SUBAGENTS_PER_MESSAGE, 1, 64)}


# ---------------------------------------------------------------- Parar (por chat)

_cancels = {}
_cancels_lock = threading.Lock()


def begin(chat_id):
    """Evento de cancelamento NOVO do pedido em andamento deste chat (um "Parar" antigo não vale)."""
    event = threading.Event()
    with _cancels_lock:
        _cancels[chat_id] = event
    return event


def end(chat_id, event):
    with _cancels_lock:
        if _cancels.get(chat_id) is event:
            del _cancels[chat_id]


def cancel(chat_id):
    """"Parar": avisa o laço do chat. True se havia um laço de ferramentas rodando."""
    with _cancels_lock:
        event = _cancels.get(chat_id)
    if event is None:
        return False
    event.set()
    return True


# ---------------------------------------------------------------- Lixeira

def recycle(path):
    """Manda `path` para a Lixeira. Usa a MESMA função da árvore (`file_actions._trash`: SHFileOperationW com
    ALLOWUNDO|SILENT|NOERRORUI|WANTNUKEWARNING, sem NOCONFIRMATION). Escolha consciente: se o Windows não puder
    reciclar, ele PERGUNTA (um diálogo no meio do laço é aceitável) em vez de apagar de vez em silêncio.
    Nunca apaga de vez: se não foi para a Lixeira levanta RecycleError e o item continua lá."""
    target = os.path.abspath(str(path))
    if not os.path.lexists(target):
        raise RecycleError("não existe")
    try:
        file_actions._trash(target)
    except OSError as exc:
        raise RecycleError(f"{exc}; nada foi apagado") from None
    if os.path.lexists(target):
        raise RecycleError("o item continua no disco; nada foi apagado")


# ---------------------------------------------------------------- comando

_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.I)
_PS_PREFIX = ("$ProgressPreference='SilentlyContinue'\n"
              "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n"
              "$OutputEncoding=[System.Text.Encoding]::UTF8\n")
# o código de saída do PowerShell é 1 quando o último comando falha; aqui vale o do programa nativo
_PS_SUFFIX = "\nif ($?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } } else { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }\n"


def _shell_argv(command):
    if os.name == "nt":
        script = _PS_PREFIX + command + _PS_SUFFIX
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        exe = shutil.which("powershell") or "powershell.exe"
        return [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    return [shutil.which("sh") or "/bin/sh", "-c", command]


def _command_env():
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "NO_COLOR": "1"})
    return env


class _Capture:
    """Guarda o COMEÇO e o FIM da saída de um comando (o fim costuma ser o erro) sem acumular o resto."""

    def __init__(self, limit):
        self.half = max(limit // 2, 1)
        self.head, self.head_n = [], 0
        self.tail, self.tail_n = collections.deque(), 0
        self.total = 0

    def add(self, line):
        line = line[:self.half * 2]
        self.total += len(line)
        if self.head_n < self.half:
            self.head.append(line)
            self.head_n += len(line)
            return
        self.tail.append(line)
        self.tail_n += len(line)
        while self.tail_n - len(self.tail[0]) >= self.half:
            self.tail_n -= len(self.tail.popleft())

    def text(self):
        head, tail = "".join(self.head), "".join(self.tail)
        omitted = self.total - len(head) - len(tail)
        if omitted > 0:
            head += f"\n[… {omitted} caracteres omitidos …]\n"
        return head + tail


def _cut(text, limit):
    """Cabeça + cauda quando passa de `limit` (o fim de uma saída de comando costuma ser o erro)."""
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return f"{text[:head]}\n[… {len(text) - limit} caracteres omitidos …]\n{text[-tail:]}"


# ---------------------------------------------------------------- resultado de uma ferramenta

class Outcome:
    """`text` vai ao modelo; `event` à tela; `summary` à troca de backend; `changed` = escreveu/rodou."""

    def __init__(self, text, ok, event, summary, changed=False):
        self.text, self.ok, self.event, self.summary, self.changed = text, ok, event, summary, changed


class _ToolError(Exception):
    """Recusa de uma ferramenta (vira "ERRO: ..." para o modelo)."""


def _short(text, limit=DETAIL_CHARS):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _arg(args, name, kind="str", required=True, default=None):
    value = args.get(name)
    if value is None:
        if required:
            raise _ToolError(f"falta o argumento '{name}'")
        return default
    if kind == "str":
        if not isinstance(value, str):
            raise _ToolError(f"'{name}' deve ser texto")
        return value
    if kind == "int":
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _ToolError(f"'{name}' deve ser um inteiro >= 0")
        return value
    if kind == "bool":
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        if not isinstance(value, bool):
            raise _ToolError(f"'{name}' deve ser true ou false")
        return value
    raise AssertionError(kind)


def _has_secret(text):
    return keys.mask_secrets(text) != text


def _diff(rel, old, new):
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{rel}", f"b/{rel}", lineterm="", n=2)
    return _cut("\n".join(lines), DIFF_CHARS)


class Session:
    """Pasta, modo e gancho de aprovação de UM pedido. `root` = `project_dir` do chat."""

    def __init__(self, root, *, chat_id, mode="edit", approve=None, config=None, cancel=None, clock=None,
                 delegator=None):
        self.root = str(files.resolve_root(root))  # FileError se a pasta não serve
        self.chat_id = chat_id
        self.mode = mode
        self.approve = approve or (lambda action, target, detail, diff: "allow")
        self.cfg = settings(config)
        self.cancel = cancel if cancel is not None else threading.Event()
        # o relógio da mensagem corre desde que a sessão nasce (decisão 5.8)
        self.clock = clock if clock is not None else MessageClock(self.cfg["max_message_seconds"])
        self.delegator = delegator  # `subagents.Delegator`: liga a ferramenta `delegar` (só o agente principal tem)
        self.steps = []          # linhas de resumo, em ordem
        self.changed = False     # alguma escrita ou comando deu certo

    @property
    def deadline(self):
        return self.clock.deadline

    @deadline.setter
    def deadline(self, value):
        self.clock.deadline = value

    def remaining(self):
        """Segundos que faltam do teto de tempo desta mensagem (pode ser <= 0)."""
        return self.clock.remaining()

    # ---- o que o modelo vê

    @property
    def can_write(self):
        return self.mode in ("ask", "edit")

    def tool_names(self):
        names = READ_TOOLS + (WRITE_TOOLS if self.can_write else ())
        return names + (DELEGATE_TOOL,) if self.delegator is not None else names

    def schemas(self):
        return [DELEGATE_SPEC if name == DELEGATE_TOOL else TOOL_SPECS[name] for name in self.tool_names()]

    def system_prompt(self):
        base = (f"Você trabalha na pasta do projeto deste chat ({self.root}). Os caminhos das ferramentas são "
                "relativos a ela; nada fora dela pode ser lido nem alterado. ")
        if self.delegator is not None:
            base += ("Para tarefas independentes que podem andar juntas, use delegar: cada item de 'tarefas' vira um "
                     "subagente (instrução completa, ele não vê esta conversa) e o resultado final de cada um volta a você. ")
        if not self.can_write:
            return base + ("Este chat está em 'só ler': você tem ler_arquivo, listar_pasta e buscar_texto. "
                           "Você NÃO pode criar, editar, apagar nem rodar comandos; se o usuário pedir, diga que o "
                           "chat está em 'só ler' e que ele precisa trocar o modo. Nunca diga que fez algo que não fez.")
        return base + ("Use as ferramentas para FAZER o que o usuário pede (criar e editar arquivos, rodar comandos) "
                       "em vez de colar código no chat. Depois de alterar algo, confira (leia o arquivo, rode o "
                       "script). Comandos rodam no PowerShell do Windows, sem entrada interativa. Só diga que criou, "
                       "editou, apagou ou executou algo se a ferramenta devolveu sucesso nesta conversa; se falhou "
                       "ou o dono negou, diga isso. Respostas finais curtas: o que foi feito e o resultado.")

    # ---- gancho único de aprovação

    def _ask(self, action, target, detail, diff=""):
        if self.cancel.is_set():
            raise Cancelled("parado")
        try:
            with self.clock.paused():  # o dono pensando não é trava silenciosa
                answer = self.approve(action, target, detail, diff)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - gancho quebrado = negar (nunca liberar por engano)
            log.warning("gancho de aprovação falhou (%s); ação negada", type(exc).__name__)
            answer = "deny"
        if self.cancel.is_set():
            raise Cancelled("parado")
        if answer not in ALLOW_ANSWERS:
            raise _ToolError(DENIED[len("ERRO: "):])

    # ---- execução

    def execute(self, name, arguments, error=None):
        """Roda UMA ferramenta. `error` = problema de argumentos que o provedor já apontou (JSON inválido)."""
        if self.cancel.is_set():
            raise Cancelled("parado")
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name not in TOOL_SPECS and name != DELEGATE_TOOL:
                raise _ToolError(f"ferramenta desconhecida: {name}. Disponíveis: {', '.join(self.tool_names())}")
            if name == DELEGATE_TOOL and self.delegator is not None:
                raise _ToolError("delegar só roda dentro do laço do modelo")
            if name not in self.tool_names():
                raise _ToolError("esta ferramenta não está disponível: o chat está em 'só ler'" if name in WRITE_TOOLS
                                 else "esta ferramenta não está disponível")
            if error:
                raise _ToolError(error)
            outcome = getattr(self, "_" + name)(args)
        except _ToolError as exc:
            outcome = self._failure(name, args, str(exc))
        except files.FileError as exc:
            outcome = self._failure(name, args, exc.message)
        except Cancelled:
            raise
        except OSError as exc:
            outcome = self._failure(name, args, f"o sistema recusou ({exc.strerror or type(exc).__name__})")
        self.steps.append(outcome.summary)
        self.changed = self.changed or outcome.changed
        return outcome

    def _failure(self, name, args, message):
        target = args.get("caminho") or args.get("de") or args.get("comando") or args.get("texto") or ""
        return Outcome("ERRO: " + message, False,
                       {"type": "tool", "name": name, "file": None, "detail": _short(f"recusado: {message}")},
                       _short(f"tentou {name} {target}: {message}", 160))

    def _event(self, name, target=None, detail=None):
        return {"type": "tool", "name": name, "file": str(target) if target else None,
                "detail": _short(detail) if detail else None}

    def _lock(self, rel):
        root_path, target, clean = files.resolve_target(self.root, rel)
        return target, clean

    def _writable_text(self, target, rel):
        """Texto atual de um arquivo que pode ser regravado; recusa binário, grande demais e com chave conhecida."""
        state = files._load_text(target)
        if state["binary"]:
            raise _ToolError("arquivo binário; não dá para editar como texto")
        if state["truncated"]:
            raise _ToolError("arquivo maior que 2 MB; só leitura")
        if _has_secret(state["content"]):
            raise _ToolError("o arquivo contém uma chave conhecida (mascarada); só leitura")
        return state

    # ---- delegar (subagentes do cockpit, decisão 5.6)

    def delegate(self, arguments, error=None):
        """Gerador da ferramenta `delegar`: emite os cartões `subagent` à medida que mudam e DEVOLVE o `Outcome`
        (`outcome = yield from session.delegate(...)`). Erro de argumento nunca é exceção: vira "ERRO: ..."."""
        if self.cancel.is_set():
            raise Cancelled("parado")
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if error:
                raise _ToolError(error)
            try:
                entries = self.delegator.parse(args)
            except ValueError as exc:
                raise _ToolError(str(exc)) from None
            results = yield from self.delegator.run(entries)
        except _ToolError as exc:
            outcome = self._failure(DELEGATE_TOOL, args, str(exc))
        else:
            text = self.delegator.format(results, self.cfg["result_chars"])
            done = sum(1 for r in results if r["state"] == "done")
            summary = _short(f"delegou {len(results)} tarefa(s): {done} terminaram, {len(results) - done} não", 160)
            outcome = Outcome(text, done > 0, self._event(DELEGATE_TOOL, None, f"{len(results)} subagente(s)"), summary,
                              changed=any(r.get("changed") for r in results))
        self.steps.append(outcome.summary)
        self.changed = self.changed or outcome.changed
        return outcome

    # ---- leitura

    def _ler_arquivo(self, args):
        rel = _arg(args, "caminho")
        start = max(_arg(args, "inicio", "int", False, 1), 1)
        limit = _arg(args, "limite", "int", False, None)
        data = files.get(self.root, rel)
        if data["type"] == "dir":
            raise _ToolError("é uma pasta; use listar_pasta")
        if data["binary"]:
            raise _ToolError("arquivo binário")
        lines = data["content"].splitlines()
        picked = lines[start - 1:] if limit is None else lines[start - 1:start - 1 + limit]
        text = "\n".join(picked)
        notes = []
        if start > 1 or len(picked) < len(lines):
            notes.append(f"linhas {start}-{start + len(picked) - 1} de {len(lines)}")
        if data["truncated"]:
            notes.append("arquivo maior que 2 MB: só o começo")
        if len(text) > self.cfg["result_chars"]:
            text = text[:self.cfg["result_chars"]]
            notes.append(f"cortado em {self.cfg['result_chars']} caracteres; use inicio/limite")
        if data["reason"] and "chave" in data["reason"]:
            notes.append("chave conhecida mascarada")
        target = os.path.join(self.root, *rel.replace("\\", "/").split("/")) if rel else self.root
        body = text if text else "(arquivo vazio)"
        return Outcome(body + (f"\n[{'; '.join(notes)}]" if notes else ""), True,
                       self._event("Read", target), _short(f"leu {rel}", 160))

    def _listar_pasta(self, args):
        rel = _arg(args, "caminho", "str", False, "")
        data = files.get(self.root, rel)
        if data["type"] != "dir":
            raise _ToolError("é um arquivo; use ler_arquivo")
        rows = []
        for entry in data["entries"][:LIST_MAX]:
            if entry["type"] == "dir":
                rows.append(entry["name"] + "/")
            else:
                rows.append(f"{entry['name']}  ({entry['size']} bytes)")
        more = len(data["entries"]) - len(rows)
        text = "\n".join(rows) or "(pasta vazia)"
        if more > 0 or data["truncated"]:
            text += f"\n[… mais {max(more, 0)} itens não listados]"
        target = os.path.join(self.root, *rel.replace("\\", "/").split("/")) if rel else self.root
        return Outcome(text, True, self._event("LS", target), _short(f"listou {rel or 'a pasta do projeto'}", 160))

    def _buscar_texto(self, args):
        needle = _arg(args, "texto")
        if not needle.strip():
            raise _ToolError("'texto' vazio")
        rel = _arg(args, "caminho", "str", False, "")
        pattern = _arg(args, "arquivos", "str", False, None)
        base, clean = self._lock(rel)
        if not os.path.exists(base):
            raise _ToolError("não encontrado")
        low = needle.lower()
        found, scanned, full = [], 0, False
        candidates = [base] if base.is_file() else None
        walker = [(str(base.parent), [], [base.name])] if candidates else os.walk(base)
        for folder, dirs, names in walker:
            dirs[:] = sorted(d for d in dirs if d not in files.IGNORED_DIRS
                             and not os.path.islink(os.path.join(folder, d))
                             and not (hasattr(os.path, "isjunction") and os.path.isjunction(os.path.join(folder, d)))
                             and not files._in_secrets(Path(folder, d)))
            for fname in sorted(names):
                if pattern and not fnmatch.fnmatch(fname, pattern):
                    continue
                path = os.path.join(folder, fname)
                if os.path.islink(path):
                    continue
                scanned += 1
                if scanned > SEARCH_MAX_FILES:
                    full = True
                    break
                try:
                    if os.path.getsize(path) > files.MAX_TEXT_BYTES:
                        continue
                    with open(path, "rb") as handle:
                        raw = handle.read()
                    if b"\x00" in raw[:files.SNIFF_BYTES]:
                        continue
                    text = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                shown = os.path.relpath(path, self.root).replace("\\", "/")
                for number, line in enumerate(text.splitlines(), 1):
                    if low in line.lower():
                        found.append(f"{shown}:{number}: {keys.mask_secrets(_short(line, SEARCH_LINE_CHARS))}")
                        if len(found) >= SEARCH_MAX_MATCHES:
                            full = True
                            break
                if full:
                    break
            if full:
                break
        text = "\n".join(found) or "(nenhum resultado)"
        if full:
            text += f"\n[busca parou no limite ({SEARCH_MAX_MATCHES} resultados / {SEARCH_MAX_FILES} arquivos); refine]"
        return Outcome(_cut(text, self.cfg["result_chars"]), True,
                       self._event("Grep", None, needle), _short(f"buscou '{needle}'", 160))

    # ---- escrita

    def _escrever_arquivo(self, args):
        rel = _arg(args, "caminho")
        content = _arg(args, "conteudo")
        target, clean = self._lock(rel)
        if not clean:
            raise _ToolError("'caminho' deve apontar para um arquivo")
        old = None
        if os.path.lexists(target):
            if target.is_dir():
                raise _ToolError("o caminho é uma pasta")
            old = self._writable_text(target, clean)["content"]
        created = old is None
        lines = len(content.splitlines())
        diff = _diff(clean, old, content) if not created else _cut(content, DIFF_CHARS)
        self._ask("write", clean, f"{'criar' if created else 'substituir'} {clean} ({lines} linhas)", diff)
        if created:
            target.parent.mkdir(parents=True, exist_ok=True)
        files.save(self.root, clean, content, force=True)
        return Outcome(f"ok: {'criou' if created else 'substituiu'} {clean} ({lines} linhas)", True,
                       self._event("Write", target), _short(f"{'criou' if created else 'substituiu'} {clean} ({lines} linhas)", 160),
                       changed=True)

    def _editar_trecho(self, args):
        rel = _arg(args, "caminho")
        old = _arg(args, "antigo")
        new = _arg(args, "novo")
        every = _arg(args, "todas", "bool", False, False)
        target, clean = self._lock(rel)
        if not clean or not os.path.isfile(target):
            raise _ToolError("arquivo não encontrado")
        if not old:
            raise _ToolError("'antigo' vazio; para criar ou substituir o arquivo use escrever_arquivo")
        state = self._writable_text(target, clean)
        text = state["content"]
        crlf = "\r\n" in text and text.count("\r\n") == text.count("\n")
        work = text.replace("\r\n", "\n") if crlf else text
        old_n, new_n = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        count = work.count(old_n)
        if count == 0:
            raise _ToolError("o trecho 'antigo' não foi encontrado (precisa ser idêntico, com espaços e quebras de linha)")
        if count > 1 and not every:
            raise _ToolError(f"o trecho aparece {count} vezes; dê mais contexto ou use todas=true")
        result = work.replace(old_n, new_n) if every else work.replace(old_n, new_n, 1)
        if crlf:
            result = result.replace("\n", "\r\n")
        self._ask("edit", clean, f"editar {clean} ({count if every else 1} trecho(s))", _diff(clean, text, result))
        files.save(self.root, clean, result, expected_mtime=state["mtime"], expected_size=state["size"])
        done = count if every else 1
        return Outcome(f"ok: editou {clean} ({done} trecho(s) trocado(s))", True,
                       self._event("Edit", target), _short(f"editou {clean}", 160), changed=True)

    def _mover_renomear(self, args):
        src_rel, dst_rel = _arg(args, "de"), _arg(args, "para")
        src, src_clean = self._lock(src_rel)
        dst, dst_clean = self._lock(dst_rel)
        if not src_clean or not dst_clean:
            raise _ToolError("a raiz do projeto não pode ser movida nem ser destino")
        if not os.path.lexists(src):
            raise _ToolError(f"'{src_clean}' não existe")
        if os.path.lexists(dst):
            raise _ToolError(f"'{dst_clean}' já existe; nada foi feito")
        self._ask("move", src_clean, f"mover {src_clean} para {dst_clean}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        return Outcome(f"ok: moveu {src_clean} para {dst_clean}", True,
                       self._event("Move", src, f"para {dst_clean}"),
                       _short(f"moveu {src_clean} para {dst_clean}", 160), changed=True)

    def _apagar(self, args):
        rel = _arg(args, "caminho")
        target, clean = self._lock(rel)
        if not clean:
            raise _ToolError("a raiz do projeto não pode ser apagada")
        if not os.path.lexists(target):
            raise _ToolError("não encontrado")
        self._ask("delete", clean, f"mandar {clean} para a Lixeira")
        try:
            recycle(target)
        except RecycleError as exc:
            raise _ToolError(str(exc)) from None
        return Outcome(f"ok: {clean} foi para a Lixeira", True,
                       self._event("Delete", target, "Lixeira"), _short(f"apagou {clean} (Lixeira)", 160), changed=True)

    def _executar_comando(self, args):
        command = _arg(args, "comando")
        if not command.strip():
            raise _ToolError("'comando' vazio")
        if len(command) > MAX_COMMAND_CHARS:
            raise _ToolError(f"comando com mais de {MAX_COMMAND_CHARS} caracteres; grave num script e rode o script")
        if ".secrets" in command.lower():
            raise _ToolError("comando recusado: a pasta de chaves é proibida")
        timeout = min(max(_arg(args, "tempo", "int", False, self.cfg["command_timeout"]), 1), MAX_COMMAND_TIMEOUT)
        timeout = max(1, min(timeout, math.ceil(self.remaining())))  # nunca passa do teto da mensagem
        self._ask("command", "", command)
        limit = self.cfg["command_output"]
        capture, timed_out = _Capture(limit), False
        try:
            run = procs.CliRun(_shell_argv(command), input_text="", cwd=self.root, env=_command_env(),
                               timeout=timeout, tag=self.chat_id)
        except OSError as exc:
            raise _ToolError(f"não consegui iniciar o comando ({exc.strerror or type(exc).__name__})") from None
        with run:
            try:
                for line in run.lines():  # sempre lê tudo: o processo nunca trava no pipe
                    capture.add(line.replace("\r\n", "\n"))
            except TimeoutError:
                timed_out = True
            stderr = run.stderr
            code = run.returncode
        if self.cancel.is_set():
            raise Cancelled("parado")
        text = capture.text()
        if stderr.strip():
            text += ("\n" if text and not text.endswith("\n") else "") + "[stderr]\n" + _cut(stderr.replace("\r\n", "\n"), limit)
        text = keys.mask_secrets(text.strip()) or "(sem saída)"
        if timed_out:
            return Outcome(f"ERRO: passou de {timeout}s; o comando foi interrompido (a árvore de processos foi encerrada)\n{text}",
                           False, self._event("command", None, f"{command} (tempo esgotado)"),
                           _short(f"executou: {command} → tempo esgotado ({timeout}s)", 200), changed=True)
        return Outcome(f"código de saída: {code}\n{text}", code == 0, self._event("command", None, command),
                       _short(f"executou: {command} → código {code}", 200), changed=True)


# ---------------------------------------------------------------- laço do modelo

_CLAIM = re.compile(
    r"\b(criei|cri(?:ou|amos)|salvei|gravei|editei|alterei|modifiquei|apaguei|removi|renomeei|movi|"
    r"executei|rodei|escrevi|atualizei|"
    r"i(?:'ve| have)? (?:created|saved|written|wrote|edited|deleted|renamed|executed|ran|run|updated|modified)|"
    r"i (?:created|saved|wrote|edited|deleted|renamed|executed|ran|updated|modified)|"
    r"(?:file|script|arquivo) (?:has been|was|foi) (?:created|saved|written|criado|salvo|gravado))\b", re.I)


def claims_action(text):
    """O texto afirma que algo foi criado/alterado/executado? (heurística para o aviso de honestidade)"""
    return bool(_CLAIM.search(text or ""))


def _estimate(backend, messages, system_text):
    pseudo = []
    for m in messages:
        extra = json.dumps(m.get("tool_calls"), ensure_ascii=False) if m.get("tool_calls") else ""
        pseudo.append({"content": (m.get("content") or "") + extra})
    return backend.estimate_request_tokens(pseudo, system_text)


def _fit(backend, messages, system_text):
    """Encolhe resultados de ferramenta (os antigos primeiro) até caber em `max_request_tokens` (Groq: 8000);
    se nem assim couber, recusa como a cadeia já faz (`request_too_large`) e ela troca de backend."""
    limit = backend.cfg.get("max_request_tokens")
    if not limit:
        return
    while _estimate(backend, messages, system_text) > limit:
        for m in messages:  # do mais antigo ao mais novo; o último só encolhe quando sozinho já não cabe
            # já cortado = nunca corta de novo (o corte + o aviso passam de SHRUNK_CHARS: sem isto o laço
            # recortava o mesmo resultado para sempre e travava o servidor — Groq, 11/11)
            if (m["role"] == "tool" and not m["content"].endswith(SHRINK_NOTE)
                    and len(m["content"]) > SHRUNK_CHARS + len(SHRINK_NOTE)):
                m["content"] = m["content"][:SHRUNK_CHARS] + SHRINK_NOTE
                break
        else:
            raise backends_mod.Unavailable(backends_mod.REQUEST_TOO_LARGE)


def step_label(name, args):
    """Texto humano do passo que vai começar ("lendo prd.md", "executando: npm test")."""
    args = args if isinstance(args, dict) else {}

    def get(key, default=""):
        value = args.get(key)
        return _short(value, 80) if isinstance(value, str) and value.strip() else default
    if name == "ler_arquivo":
        return "lendo " + get("caminho", "um arquivo")
    if name == "listar_pasta":
        return "listando " + get("caminho", "a pasta do projeto")
    if name == "buscar_texto":
        return "buscando " + get("texto", "no projeto")
    if name in ("escrever_arquivo", "editar_trecho"):
        return "editando " + get("caminho", "um arquivo")
    if name == "mover_renomear":
        return "movendo " + get("de", "um arquivo")
    if name == "apagar":
        return "apagando " + get("caminho", "um arquivo")
    if name == "executar_comando":
        return "executando: " + get("comando", "um comando")
    if name == DELEGATE_TOOL:
        tasks = args.get("tarefas")
        return f"delegando {len(tasks)} tarefa(s)" if isinstance(tasks, list) and tasks else "delegando"
    return "usando " + str(name)[:40]


def _sum_usage(total, usage):
    for key in ("input_tokens", "output_tokens"):
        value = (usage or {}).get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            total[key] = (total[key] or 0) + value


def _summary_text(steps):
    return "\n".join(f"- {line}" for line in steps[-SUMMARY_KEEP:]) or "- (nenhum passo executado)"


def _limit_label(seconds):
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def _call_model(backend, session, messages, schemas, kwargs):
    """Chama o modelo sem passar do teto da mensagem: o prazo da chamada é o menor entre o do backend e o que
    sobra, e a espera tem limite próprio (uma conexão que goteja bytes não segura o laço). Devolve o resultado
    ou `None` se o tempo acabou. Um "Parar" no meio também sai da espera."""
    left = session.remaining()
    if left <= 0:
        return None
    call_kwargs = dict(kwargs)
    call_kwargs["timeout"] = max(1, min(call_kwargs.get("timeout") or DEFAULT_MODEL_TIMEOUT, math.ceil(left)))
    box = {}
    done = threading.Event()

    def work():
        try:
            box["result"] = backends_mod.layer.chat_route(backend.id, messages, tools=schemas, **call_kwargs)
        except BaseException as exc:  # noqa: BLE001 - repassado a quem espera
            box["error"] = exc
        finally:
            done.set()
    threading.Thread(target=work, daemon=True, name="agent-model-call").start()
    while not done.wait(0.25):
        if session.cancel.is_set():
            raise Cancelled("parado")
        if session.remaining() <= 0:
            log.warning("teto de tempo da mensagem estourou esperando o modelo (%s)", backend.id)
            return None
    if "error" in box:
        raise box["error"]
    return box["result"]


def run_loop(backend, chat, text, system, session):
    """Gerador de eventos de um pedido HTTP COM ferramentas (ver o módulo)."""
    history, kwargs = backend.request(chat, text, system)
    schemas = session.schemas()
    schema_text = json.dumps(schemas, ensure_ascii=False)
    system_text = (system or "") + schema_text
    messages = history
    usage = {"input_tokens": None, "output_tokens": None}
    model = backend.model
    nudged = False
    partial = ""

    def out_of_time():
        final = session.clock.stop_text(session.steps, partial)
        return [{"type": "delta", "text": final},
                {"type": "done", "text": final, "model": model, "usage": usage, "backend": backend.id,
                 "tools": list(session.steps)}]

    for _turn in range(session.cfg["max_turns"]):
        if session.cancel.is_set():
            raise Cancelled("parado")
        if session.remaining() <= 0:
            yield from out_of_time()
            return
        if _turn:  # depois de um passo, o modelo volta a pensar (a 1ª fase "aguardando" é da cadeia)
            yield {"type": "status", "phase": "aguardando", "detail": backend.id}
        _fit(backend, messages, system_text)
        try:
            result = _call_model(backend, session, messages, schemas, kwargs)
        except backends_mod.Unavailable as exc:
            if str(exc) != "chat_incomplete" or not session.steps:
                raise
            # o modelo parou sem texto depois de trabalhar: não refaz tudo em outro backend
            final = "Terminei os passos abaixo (o modelo não escreveu um resumo):\n" + _summary_text(session.steps)
            yield {"type": "delta", "text": final}
            yield {"type": "done", "text": final, "model": model, "usage": usage, "backend": backend.id,
                   "tools": list(session.steps)}
            return
        if session.cancel.is_set():
            raise Cancelled("parado")
        if result is None:
            yield from out_of_time()
            return
        model = result.get("model") or model
        _sum_usage(usage, result.get("usage"))
        calls = result.get("tool_calls") or []
        if not calls:
            final = result["text"]
            if claims_action(final) and not session.changed:
                if session.can_write and not nudged:
                    nudged = True
                    messages.append({"role": "assistant", "content": final})
                    messages.append({"role": "user", "content": (
                        "[cockpit] Você disse que fez algo, mas nenhuma ferramenta de escrita ou comando foi executada. "
                        "Chame a ferramenta agora, ou diga claramente que NÃO fez.")})
                    continue
                final = final.rstrip() + "\n\n" + NO_CLAIM_WARNING
            yield {"type": "delta", "text": final}
            yield {"type": "done", "text": final, "model": model, "usage": usage, "backend": backend.id,
                   "tools": list(session.steps)}
            return
        messages.append({"role": "assistant", "content": result.get("text") or "", "tool_calls": calls,
                         "raw": result.get("assistant"), "raw_for": backend.id})
        partial = result.get("text") or partial
        for call in calls:
            if session.remaining() <= 0:
                yield from out_of_time()
                return
            yield {"type": "status", "phase": "ferramenta", "detail": step_label(call["name"], call["arguments"])}
            if call["name"] == DELEGATE_TOOL and session.delegator is not None:
                outcome = yield from session.delegate(call["arguments"], call.get("error"))
            else:
                outcome = session.execute(call["name"], call["arguments"], call.get("error"))
            event = dict(outcome.event)
            event["summary"] = outcome.summary
            yield event
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": outcome.text if outcome.text.strip() else "(vazio)"})
    final = (f"Parei: bati o teto de {session.cfg['max_turns']} voltas de ferramentas nesta mensagem. "
             "O que já foi feito:\n" + _summary_text(session.steps) +
             "\nPeça de novo para eu continuar a partir daí.")
    yield {"type": "delta", "text": final}
    yield {"type": "done", "text": final, "model": model, "usage": usage, "backend": backend.id,
           "tools": list(session.steps)}


# ---------------------------------------------------------------- avisos e resumo para a troca de backend

NO_TOOLS_PROMPT = ("Neste chat você NÃO tem ferramentas: não consegue criar, editar, apagar arquivos nem rodar "
                   "comandos. Nunca diga que criou, salvou, editou ou executou algo. Se o usuário pedir isso, "
                   "entregue o conteúdo completo num bloco de código, diga em que arquivo ele deve salvar e que "
                   "ele precisa salvar e rodar por conta própria.")
NOTICE_NO_TOOLS = "este modelo não edita arquivos"


def compose_system(system, extra):
    return f"{system}\n\n{extra}" if system else extra


def handoff_note(steps, source):
    """Texto que o backend seguinte recebe na frente da mensagem: o que o anterior já fez nesta tarefa."""
    return ("[o modelo anterior (" + str(source) + ") já executou estes passos nesta mesma tarefa, com ferramentas "
            "na pasta do projeto; confira o estado dos arquivos antes de repetir algo:\n"
            + _summary_text(steps) + "\n]")
