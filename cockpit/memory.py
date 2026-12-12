"""Memória compartilhada para os backends HTTP (Story 4.3): cliente do ai-memory.

O que o ai-memory é e as rotas usadas estão MEDIDAS contra o ai-memory real.
Este módulo faz duas coisas para um chat de backend HTTP (Gemini, Groq, Claude API...):

1. LER: no início do chat busca o contexto do projeto (handoffs abertos, páginas achadas pela
   pergunta e páginas recentes) e o põe no prompt de sistema (`context_for` + `compose`).
   Só LÊ: `GET .../handoffs?state=open`, `GET /api/v1/search`, `.../recent`, `.../pages/<path>`.
   NUNCA `memory_handoff_accept` nem `GET /handoff`: eles CONSOMEM o handoff (uso único) e o
   Codex, depois do Gemini, precisa ver o mesmo contexto.
2. GRAVAR: a cada N mensagens e ao fechar o chat (`record`, `close_chat`):
   - `POST /hook/batch` com `session-start`, `user-prompt-submit` (campo `prompt`), `stop` e,
     ao fechar, `session-end` (que abre o handoff para o próximo agente). `agent=cockpit-api`
     fixo, `session_id` estável por chat (`cockpit-<id>`); só o que ainda não foi enviado
     (`memory.recorded_n`), então nada duplica.
   - O que o ASSISTENTE respondeu NÃO entra pelos hooks (medido 10/11: o `Stop` guarda o corpo
     vazio; o campo `last_assistant_message` só vale com `capture_assistant` ligado no servidor
     e só para Claude Code/Codex/OpenCode). Por isso a conversa inteira vai também como UMA
     página, `cockpit/<id-do-chat>.md`, regravada por inteiro (`memory_write_page`, idempotente):
     o que foi combinado com a IA fica achável por busca e legível por qualquer backend/CLI.

Projeto da memória = a pasta do chat (`project_dir`), com o MESMO critério dos hooks de CLI do
ai-memory: workspace `default`, projeto = nome da pasta exatamente como está no disco (medido
11/2026: um hook só com `cwd` cai em `default/<nome da pasta>`, maiúsculas e espaços
preservados; o nome do projeto é sensível a maiúsculas; `.../Projetos/ai-cockpit` cai em
`default/ai-cockpit`); um `.ai-memory.toml` com
`workspace`/`project` na pasta ou acima dela manda, como nos hooks. Chat sem pasta: sem memória.

Falha de qualquer tipo (servidor fora, token ausente/recusado, prazo) = `MemoryOff`: o chat
segue sem memória e a tela mostra "memória desligada". Prazo total de uma leitura: `TIMEOUT`
(2 s). O token (`%LOCALAPPDATA%\\ai-memory\\auth-tokens\\default`) só vai ao cabeçalho
Authorization; não vai a log, evento nem mensagem de erro.

Estado em `chat["memory"]`: {project, injected_at, recorded_at, state, reason, recorded_n,
session, open}. `state`: "on" | "off" | "no_folder".
"""
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from . import chats, keys
from .logsetup import get_logger

TIMEOUT = 2.0                     # segundos, por chamada e no total de uma leitura de contexto
DEFAULTS = {
    "enabled": True,
    "base_url": "http://127.0.0.1:49374",
    "workspace": "default",
    "max_context_chars": 4000,
    "record_every_n": 4,
}
AGENT = "cockpit-api"
EXTENSION = "ai-cockpit"
STATE_ON, STATE_OFF, STATE_NO_FOLDER = "on", "off", "no_folder"
LABEL_OFF = "memória desligada"
LABEL_NO_FOLDER = "sem pasta"
TRUNCATED = "\n[… contexto cortado: limite de {cap} caracteres]"
HEADER = ("Memória compartilhada (ai-memory), projeto «{project}». São registros de conversas "
          "anteriores neste projeto, com esta ou outras IAs; use só se ajudar na pergunta.")
NEGATIVE_TTL = 15.0               # após uma falha, não tenta de novo por este tempo (segundos)
PAGE_PREFIX = "cockpit/"
PAGE_MESSAGE_MAX = 2000           # caracteres por mensagem na página da conversa
PAGE_MAX = 40000                  # tamanho da página (fica o fim da conversa)
MAX_HANDOFFS = 3
MAX_PAGES = 3
SEARCH_WORDS = 8

log = get_logger("memory")


class MemoryOff(Exception):
    """ai-memory indisponível (fora do ar, sem token, recusou, demorou). `str(exc)` = motivo.
    `installed` é False só quando o token nem existe (ai-memory nunca instalado nesta máquina):
    aí o estado fica gravado no chat, mas o chat não recebe aviso (não há o que "religar")."""

    def __init__(self, reason, installed=True):
        super().__init__(reason)
        self.installed = installed


# ---------------------------------------------------------------- config

def settings(config):
    """Config do bloco `memory` com padrões, ou None se ausente/desligada (nada de rede)."""
    block = (config or {}).get("memory")
    if not isinstance(block, dict):
        return None
    cfg = {**DEFAULTS, **block}
    return cfg if cfg.get("enabled") else None


# ---------------------------------------------------------------- projeto

def _marker_value(text, key):
    match = re.search(r'(?m)^\s*' + key + r'\s*=\s*"([^"]*)"\s*$', text)
    return match.group(1).strip() if match else None


def _marker(folder):
    """(workspace|None, project|None) do `.ai-memory.toml` mais próximo (pasta ou acima, até o
    home), que declare workspace ou project; (None, None) se não houver."""
    try:
        start = Path(folder)
        home = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or "")
        for directory in (start, *start.parents):
            candidate = directory / ".ai-memory.toml"
            if candidate.is_file():
                text = candidate.read_bytes().decode("utf-8-sig", "replace")
                workspace, project = _marker_value(text, "workspace"), _marker_value(text, "project")
                if workspace or project:
                    return workspace, project
            if str(home) and directory == home:
                break
    except OSError:
        pass
    return None, None


def project_for(project_dir, cfg):
    """(workspace, projeto) da pasta do chat, ou None se o chat não tem pasta utilizável."""
    if not isinstance(project_dir, str) or not project_dir.strip():
        return None
    folder = project_dir.strip()
    marker_ws, marker_project = _marker(folder)
    name = marker_project or PureWindowsPath(folder).name.strip()
    if not name:
        return None
    return (marker_ws or cfg.get("workspace") or DEFAULTS["workspace"]), name


# ---------------------------------------------------------------- HTTP

def token_path():
    base = os.environ.get("AI_MEMORY_DATA_DIR", "").strip()
    if not base:
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ai-memory")
    return Path(base) / "auth-tokens" / "default"


def _token():
    try:
        value = token_path().read_bytes().decode("utf-8-sig").strip()
    except OSError:
        raise MemoryOff("token do ai-memory ausente", installed=False) from None
    if not value:
        raise MemoryOff("token do ai-memory vazio")
    return value


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # servidor local: sem proxy


def _request(cfg, method, path, *, body=None, deadline=None, accept="application/json",
             auth=True):
    """Resposta (texto) ou MemoryOff. 404 vira None. Nunca mostra o token."""
    remaining = TIMEOUT if deadline is None else min(TIMEOUT, deadline - time.monotonic())
    if remaining <= 0.05:
        raise MemoryOff("prazo esgotado")
    headers = {"Accept": accept}
    if auth:
        headers["Authorization"] = "Bearer " + _token()
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = str(cfg["base_url"]).rstrip("/") + path
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(request, timeout=remaining) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (401, 403):
            raise MemoryOff("o ai-memory recusou o token") from None
        raise MemoryOff(f"o ai-memory respondeu HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError,
            http.client.HTTPException):
        raise MemoryOff("o ai-memory não responde") from None


def _json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        raise MemoryOff("resposta ilegível do ai-memory") from None


def _get_json(cfg, path, deadline):
    text = _request(cfg, "GET", path, deadline=deadline)
    return None if text is None else _json(text)


def _mcp(cfg, tool, arguments, deadline=None):
    """Chama uma ferramenta MCP (`POST /mcp`, sem sessão). Devolve o texto do resultado;
    erro da ferramenta = MemoryOff."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": arguments}}
    text = _request(cfg, "POST", "/mcp", body=payload, deadline=deadline,
                    accept="application/json, text/event-stream")
    if text is None:
        raise MemoryOff("rota /mcp não encontrada")
    stripped = text.lstrip()
    if not stripped.startswith("{"):  # Streamable HTTP pode responder como SSE
        lines = [ln[5:].strip() for ln in stripped.splitlines() if ln.startswith("data:")]
        stripped = lines[-1] if lines else ""
    reply = _json(stripped)
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, dict) or reply.get("error"):
        raise MemoryOff("o ai-memory recusou a chamada MCP")
    parts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)]
    if result.get("isError"):
        raise MemoryOff("a ferramenta " + tool + " falhou: " + keys.mask_secrets(" ".join(parts))[:160])
    return "\n".join(parts)


def healthy(config, timeout=1.0):
    """True se `/healthz` responde 200 (não exige token)."""
    cfg = settings(config)
    if cfg is None:
        return False
    try:
        request = urllib.request.Request(str(cfg["base_url"]).rstrip("/") + "/healthz")
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError,
            http.client.HTTPException):
        return False


def status(config):
    """Estado do ai-memory para o painel: {enabled, state, label, reason}."""
    cfg = settings(config)
    if cfg is None:
        return {"enabled": False, "state": STATE_OFF, "label": LABEL_OFF,
                "reason": "desligada na config"}
    if not healthy(config):
        return {"enabled": True, "state": STATE_OFF, "label": LABEL_OFF,
                "reason": "o ai-memory não responde"}
    try:
        _token()
    except MemoryOff as exc:
        return {"enabled": True, "state": STATE_OFF, "label": LABEL_OFF, "reason": str(exc)}
    return {"enabled": True, "state": STATE_ON, "label": "memória ligada", "reason": ""}


# ---------------------------------------------------------------- ler contexto

def _truncate(text, cap):
    """Corta em `cap` caracteres (inclusive o aviso), na última quebra de linha/espaço."""
    if len(text) <= cap:
        return text
    marker = TRUNCATED.format(cap=cap)
    room = max(0, cap - len(marker))
    cut = text[:room]
    for sep in ("\n", " "):
        at = cut.rfind(sep)
        if at > room * 0.6:
            cut = cut[:at]
            break
    return cut.rstrip() + marker


def _clean(text):
    """Texto de memória para o prompt: sem chave, sem excesso de linhas em branco."""
    return re.sub(r"\n{3,}", "\n\n", keys.mask_secrets(str(text or "")).strip())


def _search_query(text):
    """Expressão FTS5 segura (palavras soltas com OR) a partir da mensagem do usuário."""
    words = []
    for word in re.findall(r"\w{3,}", text or "", flags=re.UNICODE):
        if word.lower() not in (w.lower() for w in words):
            words.append(word)
        if len(words) >= SEARCH_WORDS:
            break
    return " OR ".join(f'"{w}"' for w in words)


def _handoff_section(handoffs, cap):
    lines = []
    for item in handoffs[:MAX_HANDOFFS]:
        if not isinstance(item, dict):
            continue
        parts = [str(item.get("summary") or "").strip()]
        for label, key in (("Em aberto", "open_questions"), ("Próximos passos", "next_steps")):
            values = [str(v).strip() for v in item.get(key) or [] if str(v).strip()]
            if values:
                parts.append(label + ": " + "; ".join(values))
        text = " ".join(p for p in parts if p)
        if text:
            lines.append("- " + text)
    if not lines:
        return ""
    return _truncate("## Pendências abertas (handoff)\n" + _clean("\n".join(lines)), cap)


def _page_paths(cfg, workspace, project, query, deadline):
    paths = []
    base = f"/api/v1/workspaces/{_q(workspace)}/projects/{_q(project)}"
    if query:
        hits = _get_json(cfg, f"/api/v1/search?q={urllib.parse.quote(query)}"
                              f"&workspace={_q(workspace)}&project={_q(project)}", deadline)
        for hit in hits if isinstance(hits, list) else []:
            if isinstance(hit, dict) and isinstance(hit.get("path"), str):
                paths.append(hit["path"])
    recent = _get_json(cfg, base + "/recent?limit=" + str(MAX_PAGES), deadline)
    for page in recent if isinstance(recent, list) else []:
        if isinstance(page, dict) and isinstance(page.get("path"), str):
            paths.append(page["path"])
    unique = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique[:MAX_PAGES]


def _q(value):
    return urllib.parse.quote(str(value), safe="")


def _page_section(cfg, workspace, project, path, cap, deadline):
    base = f"/api/v1/workspaces/{_q(workspace)}/projects/{_q(project)}"
    page = _get_json(cfg, base + "/pages/" + urllib.parse.quote(path, safe="/"), deadline)
    if not isinstance(page, dict):
        return ""
    body = _clean(page.get("body_markdown"))
    if not body:
        return ""
    title = str(page.get("title") or path).strip()
    return _truncate(f"## {title}\n{body}", cap)


class Context:
    """Resultado de `context_for`: texto para o sistema (pode ser vazio) e o projeto."""

    def __init__(self, project, text):
        self.project = project
        self.text = text


def context_for(project_dir, query, cfg):
    """Context do projeto da pasta (só leitura). `MemoryOff` se o ai-memory falhou;
    projeto ainda inexistente no ai-memory = Context com texto vazio ("ainda sem memória")."""
    scope = project_for(project_dir, cfg)
    if scope is None:
        raise ValueError("chat sem pasta de projeto")
    workspace, project = scope
    cap = int(cfg.get("max_context_chars") or DEFAULTS["max_context_chars"])
    deadline = time.monotonic() + TIMEOUT
    base = f"/api/v1/workspaces/{_q(workspace)}/projects/{_q(project)}"
    handoffs = _get_json(cfg, base + "/handoffs?state=open", deadline)  # 1ª chamada: falha = off
    if handoffs is None:  # 404: projeto ainda não existe na memória
        return Context(project, "")
    sections = [_handoff_section(handoffs.get("handoffs") if isinstance(handoffs, dict) else [],
                                 max(300, cap // 3))]
    try:
        for path in _page_paths(cfg, workspace, project, _search_query(query), deadline):
            sections.append(_page_section(cfg, workspace, project, path, max(300, cap // 3),
                                          deadline))
    except MemoryOff as exc:  # o que já veio vale; só o resto fica de fora
        log.info("contexto parcial de %s/%s: %s", workspace, project, exc)
    body = "\n\n".join(s for s in sections if s)
    if not body:
        return Context(project, "")
    return Context(project, _truncate(HEADER.format(project=project) + "\n\n" + body, cap))


def compose(system, context_text):
    """Prompt de sistema final: o original (se houver) + o contexto de memória."""
    if not context_text:
        return system
    return f"{system}\n\n{context_text}" if system else context_text


# cache por (chat, projeto) dentro do processo: o sistema vai em TODO pedido HTTP, mas a busca
# é feita uma vez (início do chat). Falha fica em cache por NEGATIVE_TTL para não segurar cada turno.
_cache = {}
_cache_guard = threading.Lock()


def _forget(chat_id):
    with _cache_guard:
        for key in [k for k in _cache if k[0] == chat_id]:
            del _cache[key]


def _iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def prepare(chat, text, config):
    """Contexto para este pedido de backend HTTP. Devolve (system_text, info) onde `info` é
    None (memória desligada na config ou chat sem pasta) ou um dict
    {state, project?, chars?, reason?, injected?} que a cadeia anuncia e grava em `chat.memory`.
    Nunca levanta."""
    cfg = settings(config)
    if cfg is None:
        return "", None
    chat_id = chat.get("id")
    scope = project_for(chat.get("project_dir"), cfg)
    if scope is None:
        if (chat.get("memory") or {}).get("state") != STATE_NO_FOLDER:
            _save(chat_id, state=STATE_NO_FOLDER, reason=LABEL_NO_FOLDER)
        return "", {"state": STATE_NO_FOLDER, "reason": LABEL_NO_FOLDER, "announce": False}
    project = scope[1]
    key = (chat_id, f"{scope[0]}/{project}")
    with _cache_guard:
        cached = _cache.get(key)
    if cached is not None:
        if cached["kind"] == "ok":
            return cached["text"], {"state": STATE_ON, "project": project,
                                    "chars": len(cached["text"]), "announce": False}
        if time.monotonic() - cached["at"] < NEGATIVE_TTL:
            return "", {"state": STATE_OFF, "project": project, "reason": cached["reason"],
                        "announce": False}
    try:
        context = context_for(chat.get("project_dir"), text, cfg)
    except MemoryOff as exc:
        reason = str(exc)
        with _cache_guard:
            _cache[key] = {"kind": "off", "at": time.monotonic(), "reason": reason,
                           "announce": exc.installed}
        log.info("chat %s: memória desligada (%s)", chat_id, reason)
        _save(chat_id, state=STATE_OFF, reason=reason, project=project)
        return "", {"state": STATE_OFF, "project": project, "reason": reason,
                    "announce": exc.installed}
    with _cache_guard:
        _cache[key] = {"kind": "ok", "at": time.monotonic(), "text": context.text}
    _save(chat_id, state=STATE_ON, reason="", project=project, injected_at=_iso_now())
    log.info("chat %s: memória de %s lida (%d caracteres)", chat_id, project, len(context.text))
    return context.text, {"state": STATE_ON, "project": project, "chars": len(context.text),
                          "announce": True}


def _save(chat_id, **fields):
    try:
        chats.update_memory(chat_id, **fields)
    except (chats.ChatNotFound, chats.ChatCorrupt, ValueError, OSError) as exc:
        log.warning("chat %s: estado da memória não gravado (%s)", chat_id, type(exc).__name__)


# ---------------------------------------------------------------- gravar

_record_locks = {}
_record_locks_guard = threading.Lock()


def _record_lock(chat_id):
    with _record_locks_guard:
        return _record_locks.setdefault(chat_id, threading.Lock())


def session_id(chat_id, seq):
    return f"cockpit-{chat_id}" + (f"-{seq}" if seq > 1 else "")


def _recordable(messages, cli_backends):
    """Índices das mensagens que este módulo grava: tudo que não é troca com CLI (o CLI grava
    por conta própria, pelos hooks do ai-memory) e mensagens `system` ficam de fora."""
    skip = set()
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant" and msg.get("backend") in cli_backends:
            skip.add(i)
            if i > 0 and messages[i - 1].get("role") == "user":
                skip.add(i - 1)
    return [i for i, m in enumerate(messages)
            if i not in skip and m.get("role") in ("user", "assistant")]


def render_page(chat, messages, indices):
    """Texto da página `cockpit/<id>.md`: a conversa (fim dela se passar de PAGE_MAX)."""
    blocks = []
    for i in indices:
        msg = messages[i]
        who = "Usuário" if msg["role"] == "user" else f"Assistente ({msg.get('backend') or '?'})"
        content = keys.mask_secrets(str(msg.get("content", "")).strip())
        if len(content) > PAGE_MESSAGE_MAX:
            content = content[:PAGE_MESSAGE_MAX].rstrip() + " […]"
        blocks.append(f"**{who}:** {content}")
    text = "\n\n".join(blocks)
    if len(text) > PAGE_MAX:
        text = "[… começo da conversa omitido]\n\n" + text[-PAGE_MAX:]
    return text


def _hook_url(event, workspace, project, project_dir, sid):
    query = urllib.parse.urlencode({
        "event": event, "agent": AGENT, "extension": EXTENSION, "workspace": workspace,
        "project": project, "cwd": project_dir, "session_id": sid}, quote_via=urllib.parse.quote)
    return "/hook?" + query


def record(chat_id, config, cli_backends=(), *, force=False, end=False):
    """Grava no ai-memory o que ainda não foi gravado do chat. Devolve True se gravou.

    Só age quando há >= `record_every_n` mensagens novas (ou `force`/`end`). `end` fecha a
    sessão (`session-end` abre o handoff para o próximo agente). Nunca levanta: falha vira
    `chat.memory.state = "off"` e é tentada de novo no próximo gatilho (o que já foi gravado
    não é reenviado: `recorded_n` só avança depois do envio)."""
    cfg = settings(config)
    if cfg is None:
        return False
    with _record_lock(chat_id):
        try:
            chat = chats.load(chat_id)
        except (chats.ChatNotFound, chats.ChatCorrupt):
            return False
        scope = project_for(chat.get("project_dir"), cfg)
        if scope is None:
            return False
        workspace, project = scope
        memory = chat.get("memory") if isinstance(chat.get("memory"), dict) else {}
        messages = chat["messages"]
        done = min(int(memory.get("recorded_n") or 0), len(messages))
        pending = len(messages) - done
        if pending <= 0 and not (end and memory.get("open")):
            return False
        if not force and not end and pending < int(cfg["record_every_n"]):
            return False
        seq = int(memory.get("session") or 1)
        is_open = bool(memory.get("open"))
        sid = session_id(chat_id, seq)
        project_dir = chat["project_dir"]
        recordable = _recordable(messages, set(cli_backends))
        new = [i for i in recordable if i >= done]
        items = []
        if not is_open and new:
            items.append(_hook_item("session-start", workspace, project, project_dir, sid))
        for i in new:
            msg = messages[i]
            if msg["role"] == "user":
                items.append(_hook_item("user-prompt-submit", workspace, project, project_dir, sid,
                                        prompt=keys.mask_secrets(str(msg.get("content", "")))))
            else:
                items.append(_hook_item("stop", workspace, project, project_dir, sid))
        opened = is_open or bool(new)
        if end and opened:
            items.append(_hook_item("session-end", workspace, project, project_dir, sid))
        try:
            if recordable:  # a página 1º: regravar por inteiro é idempotente; o lote não é
                _mcp(cfg, "memory_write_page", {
                    "workspace": workspace, "project": project,
                    "path": f"{PAGE_PREFIX}{chat_id}.md",
                    "title": keys.mask_secrets("Chat do cockpit: " + chats.display_title(chat)),
                    "body": render_page(chat, messages, recordable),
                    "kind": "conversation", "tier": "episodic", "tags": [EXTENSION]},
                     deadline=time.monotonic() + 2 * TIMEOUT)
            if items:
                text = _request(cfg, "POST", "/hook/batch", body=items,
                                deadline=time.monotonic() + 2 * TIMEOUT)
                result = _json(text) if text else {}
                if not isinstance(result, dict) or result.get("accepted") != len(items):
                    raise MemoryOff("o ai-memory não aceitou todos os eventos")
        except MemoryOff as exc:
            log.info("chat %s: gravação adiada (%s)", chat_id, exc)
            _save(chat_id, state=STATE_OFF, reason=str(exc), project=project)
            return False
        fields = {"state": STATE_ON, "reason": "", "project": project,
                  "recorded_n": len(messages), "recorded_at": _iso_now(),
                  "session": seq, "open": opened}
        if end and opened:
            fields.update(session=seq + 1, open=False)
        _save(chat_id, **fields)
        log.info("chat %s: gravado em %s/%s (%d mensagens novas, %d eventos)", chat_id,
                 workspace, project, len(new), len(items))
        return True


def _hook_item(event, workspace, project, project_dir, sid, prompt=None):
    body = {"session_id": sid, "cwd": project_dir}
    if prompt is not None:
        body["prompt"] = prompt
    return {"url": _hook_url(event, workspace, project, project_dir, sid), "body": body}


def record_async(chat_id, config, cli_backends=()):
    """`record` numa thread daemon (a resposta do chat não espera). Devolve a thread."""
    def work():
        try:
            record(chat_id, config, cli_backends)
        except Exception as exc:  # noqa: BLE001 - memória nunca derruba o app
            log.warning("chat %s: erro ao gravar memória (%s)", chat_id, type(exc).__name__)
    thread = threading.Thread(target=work, name=f"memory-record-{chat_id}", daemon=True)
    thread.start()
    return thread


def close_chat(chat_id, config, cli_backends=()):
    """Fecha a conversa na memória: grava o que falta e encerra a sessão (abre o handoff).
    Síncrono, com prazos curtos. Devolve True se gravou algo. Nunca levanta."""
    try:
        result = record(chat_id, config, cli_backends, force=True, end=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("chat %s: erro ao fechar memória (%s)", chat_id, type(exc).__name__)
        return False
    _forget(chat_id)
    return result
