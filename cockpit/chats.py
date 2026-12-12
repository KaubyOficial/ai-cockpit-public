"""Conversas do AI Cockpit: data/chats/<id>.json, gravação atômica.

Formato (EPIC-01 §5, mais `title`, `paid` e `updated`):
{id, pane, created, updated, title, backend, model, paid, project_dir, mode, mcp, tier, effort,
 memory:{project, injected_at, recorded_at, ...}|None,   (ver memory.py)
 messages:[{role, content, backend, model, ts, tokens, tools?, elapsed_ms?}],
 cli_session:{claude?, claude_fcc?, codex?},
 events:[{ts, type:"fallback"|"handoff"|"error", from, to, reason}
          | {ts, type:"subagent", id, parent, title, backend, model, state, step, since, steps, text?, reason?,
             elapsed_ms?, background?}]}   (cartão de subagente, Épico 10: um por `id`, ver `upsert_subagent`)

Regras: o id que vem de fora é validado por regex antes de virar caminho;
a gravação usa temporário na mesma pasta + fsync + os.replace (o arquivo
antigo nunca fica pela metade); leitura-modifica-grava do mesmo chat é
serializada por um lock por id. Nenhuma chave é gravada e o conteúdo das
mensagens nunca vai para o log (só id e tamanhos).
"""
import json
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone

from . import paths
from .logsetup import get_logger

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
MODES = ("read", "ask", "edit")  # só ler · pode editar pedindo · pode editar sem pedir (chat antigo com edit segue edit)
TOOL_NOTES_MAX = 40
TOOL_NOTE_CHARS = 300
ROLES = ("user", "assistant", "system")
EVENT_TYPES = ("fallback", "handoff", "error")
SUBAGENT_STATES = ("running", "done", "failed", "stopped")
SUBAGENT_STEPS_MAX = 40
SUBAGENT_TEXT_CHARS = 8000
SETTABLE = (
    "backend", "model", "paid", "mode", "pane", "project_dir", "title",
    "cli_session", "memory", "mcp", "tier", "effort",
)
TIERS = ("simples", "dia", "parrudo", "inteligente")   # Épico 10: o nível de modelo escolhido no chat
EFFORT_MAX = 40
MEMORY_KEYS = ("project", "injected_at", "recorded_at", "state", "reason", "recorded_n",
               "session", "open")
NEW_CHAT_TITLE = "Novo chat"
TITLE_MAX = 200
DERIVED_TITLE_MAX = 60
_CLI_KEYS = ("claude", "claude_fcc", "codex")  # claude_fcc = Claude Code com modelo grátis (FCC): sessão própria
_REPLACE_RETRIES = 5

log = get_logger("chats")

_locks: dict = {}
_locks_guard = threading.Lock()


class ChatNotFound(LookupError):
    """Não existe chat com esse id."""


class ChatCorrupt(ValueError):
    """O arquivo do chat existe, mas não é um chat válido."""


# ---------------------------------------------------------------- helpers

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def check_id(chat_id) -> str:
    """Devolve o id se for seguro como nome de arquivo; senão ValueError."""
    if not isinstance(chat_id, str) or not ID_RE.fullmatch(chat_id):
        raise ValueError("id de chat inválido (use só letras, números, _ e -)")
    return chat_id


def _lock_for(chat_id: str) -> threading.RLock:
    with _locks_guard:
        lock = _locks.get(chat_id)
        if lock is None:
            lock = _locks[chat_id] = threading.RLock()
        return lock


def _path(chat_id: str):
    return paths.chats_dir() / (check_id(chat_id) + ".json")


def _new_id() -> str:
    return time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(4)


def _check_mode(mode):
    if mode not in MODES:
        raise ValueError("mode deve ser 'read', 'ask' ou 'edit'")
    return mode


def _check_pane(pane):
    if pane is None:
        return None
    if isinstance(pane, bool) or not isinstance(pane, int) or not 1 <= pane <= 3:
        raise ValueError("pane deve ser 1, 2, 3 ou None")
    return pane


def _check_project_dir(value):
    if value is not None and not isinstance(value, str):
        raise ValueError("project_dir deve ser texto ou None")
    return value


def _check_text(name, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} deve ser um texto não vazio")
    return value


def _check_paid(paid):
    if not isinstance(paid, bool):
        raise ValueError("paid deve ser true ou false")
    return paid


def _check_mcp(value):
    if not isinstance(value, bool):
        raise ValueError("mcp deve ser true ou false")
    return value


def _check_tier(value):
    """Nível de modelo do chat (Épico 10): um dos 4, ou None = o padrão do backend (⚙)."""
    if value is not None and value not in TIERS:
        raise ValueError("tier deve ser " + ", ".join(TIERS) + " ou null")
    return value


def _check_effort(value):
    """Esforço de raciocínio do chat (só Codex/OpenAI usam): texto curto ou None = o do nível."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > EFFORT_MAX:
        raise ValueError(f"effort deve ser um texto de 1 a {EFFORT_MAX} caracteres ou null")
    return value.strip()


def _check_title(title):
    if not isinstance(title, str) or not title.strip():
        raise ValueError("título não pode ser vazio")
    title = " ".join(title.split())
    if len(title) > TITLE_MAX:
        raise ValueError(f"título passa de {TITLE_MAX} caracteres")
    return title


def _check_cli_session(value):
    if not isinstance(value, dict):
        raise ValueError("cli_session deve ser um objeto")
    out = {}
    for key, val in value.items():
        if key not in _CLI_KEYS:
            raise ValueError(f"cli_session: chave desconhecida '{key}'")
        if not isinstance(val, str) or not val:
            raise ValueError(f"cli_session.{key} deve ser texto não vazio")
        out[key] = val
    return out


def _check_tokens(tokens):
    if tokens is None:
        return None
    if (
        not isinstance(tokens, dict)
        or set(tokens) != {"input", "output"}
        or any(isinstance(v, bool) or not isinstance(v, int) or v < 0
               for v in tokens.values())
    ):
        raise ValueError("tokens deve ser {input, output} (inteiros) ou None")
    return {"input": tokens["input"], "output": tokens["output"]}


def _check_memory(value):
    """`memory` do chat (Story 4.3): objeto só com as chaves de MEMORY_KEYS, ou None."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("memory deve ser um objeto ou None")
    unknown = sorted(set(value) - set(MEMORY_KEYS))
    if unknown:
        raise ValueError("memory: chave desconhecida '" + unknown[0] + "'")
    return dict(value)


_VALIDATORS = {
    "backend": lambda v: _check_text("backend", v),
    "model": lambda v: _check_text("model", v),
    "paid": _check_paid,
    "mode": _check_mode,
    "pane": _check_pane,
    "project_dir": _check_project_dir,
    "title": _check_title,
    "cli_session": _check_cli_session,
    "memory": _check_memory,
    "mcp": _check_mcp,
    "tier": _check_tier,
    "effort": _check_effort,
}


def display_title(chat: dict) -> str:
    """Título gravado, ou o início da 1ª mensagem do usuário, ou 'Novo chat'."""
    title = chat.get("title")
    if isinstance(title, str) and title.strip():
        return title
    for msg in chat.get("messages", []):
        if msg.get("role") == "user":
            text = " ".join(str(msg.get("content", "")).split())
            if text:
                if len(text) > DERIVED_TITLE_MAX:
                    return text[: DERIVED_TITLE_MAX - 1].rstrip() + "…"
                return text
    return NEW_CHAT_TITLE


# ---------------------------------------------------------------- disco

def _atomic_write(path, data: bytes) -> None:
    """Temporário na mesma pasta + fsync + os.replace. Se algo falhar, o
    arquivo antigo fica intacto e o temporário é removido."""
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + path.stem + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                # Windows: antivírus/indexador segurando o destino por instantes.
                if attempt == _REPLACE_RETRIES - 1:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read(chat_id: str) -> dict:
    path = _path(chat_id)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ChatNotFound(f"chat '{chat_id}' não existe") from None
    try:
        chat = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ChatCorrupt(f"chat '{chat_id}' está corrompido: {exc}") from None
    if (
        not isinstance(chat, dict)
        or chat.get("id") != chat_id
        or not isinstance(chat.get("messages"), list)
        or not isinstance(chat.get("events"), list)
    ):
        raise ChatCorrupt(f"chat '{chat_id}' está corrompido: estrutura inválida")
    return chat


def _write(chat: dict) -> dict:
    chat_id = check_id(chat.get("id"))
    path = _path(chat_id)
    chat["updated"] = _now()
    data = json.dumps(chat, ensure_ascii=False, indent=2).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, data)
    log.info("chat %s gravado (%d bytes, %d mensagens)",
             chat_id, len(data), len(chat.get("messages", [])))
    return chat


# ---------------------------------------------------------------- API

def new_chat(backend, model, *, pane=None, project_dir=None, mode="read",
             paid=False, mcp=False, tier=None, effort=None) -> dict:
    """Cria e grava um chat vazio; devolve o dict."""
    now = _now()
    chat = {
        "id": _new_id(),
        "pane": _check_pane(pane),
        "created": now,
        "updated": now,
        "title": None,
        "backend": _check_text("backend", backend),
        "model": _check_text("model", model),
        "paid": _check_paid(paid),
        "project_dir": _check_project_dir(project_dir),
        "mode": _check_mode(mode),
        "mcp": _check_mcp(mcp),
        "tier": _check_tier(tier),
        "effort": _check_effort(effort),
        "messages": [],
        "cli_session": {},
        "memory": None,
        "events": [],
    }
    with _lock_for(chat["id"]):
        return _write(chat)


def load(chat_id) -> dict:
    """Abre um chat. ChatNotFound se não existe; ChatCorrupt se estragado."""
    check_id(chat_id)
    with _lock_for(chat_id):
        return _read(chat_id)


def save(chat: dict) -> dict:
    """Grava o chat inteiro (atômico) e atualiza `updated`. Para mudar um
    chat que outras threads também mexem, prefira as funções abaixo."""
    if not isinstance(chat, dict):
        raise ValueError("chat deve ser um dict")
    chat_id = check_id(chat.get("id"))
    with _lock_for(chat_id):
        return _write(chat)


def _mutate(chat_id, change) -> dict:
    check_id(chat_id)
    with _lock_for(chat_id):
        chat = _read(chat_id)
        change(chat)
        return _write(chat)


def list_chats() -> list:
    """Resumos {id,title,backend,updated,pane,n_messages}, do mais recente.
    Arquivo corrompido é pulado com aviso no log."""
    folder = paths.chats_dir()
    if not folder.is_dir():
        return []
    out = []
    for path in folder.glob("*.json"):
        if not ID_RE.fullmatch(path.stem):
            continue
        try:
            with _lock_for(path.stem):
                chat = _read(path.stem)
        except ChatNotFound:
            continue  # apagado entre o glob e a leitura
        except (ChatCorrupt, OSError) as exc:
            log.warning("chat %s ignorado na lista: %s", path.stem, exc)
            continue
        out.append({
            "id": chat["id"],
            "title": display_title(chat),
            "backend": chat.get("backend"),
            "updated": chat.get("updated") or chat.get("created") or "",
            "pane": chat.get("pane"),
            "n_messages": len(chat["messages"]),
        })
    out.sort(key=lambda s: (s["updated"], s["id"]), reverse=True)
    return out


def rename(chat_id, title) -> dict:
    title = _check_title(title)
    return _mutate(chat_id, lambda c: c.__setitem__("title", title))


def delete(chat_id) -> None:
    check_id(chat_id)
    with _lock_for(chat_id):
        try:
            _path(chat_id).unlink()
        except FileNotFoundError:
            raise ChatNotFound(f"chat '{chat_id}' não existe") from None
    log.info("chat %s apagado", chat_id)


def _check_tool_notes(notes):
    """Passos de ferramenta de uma resposta (linhas curtas) ou None."""
    if notes is None:
        return None
    if not isinstance(notes, (list, tuple)) or not all(isinstance(n, str) for n in notes):
        raise ValueError("tools deve ser uma lista de textos ou None")
    clean = [" ".join(n.split())[:TOOL_NOTE_CHARS] for n in notes if n.strip()]
    return clean[-TOOL_NOTES_MAX:] or None


def append_message(chat_id, role, content, *, backend, model,
                   tokens=None, tools=None, elapsed_ms=None) -> dict:
    """Acrescenta uma mensagem ao fim; devolve o chat atualizado. `tools` = o que a resposta
    fez com ferramentas (linhas curtas); só entra na mensagem quando há algo."""
    if role not in ROLES:
        raise ValueError("role deve ser user, assistant ou system")
    if not isinstance(content, str):
        raise ValueError("content deve ser texto")
    message = {
        "role": role,
        "content": content,
        "backend": backend,
        "model": model,
        "ts": _now(),
        "tokens": _check_tokens(tokens),
    }
    notes = _check_tool_notes(tools)
    if notes:
        message["tools"] = notes
    if elapsed_ms is not None:  # tempo total da resposta (Story 9.4)
        if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, int) or elapsed_ms < 0:
            raise ValueError("elapsed_ms deve ser inteiro >= 0 ou None")
        message["elapsed_ms"] = elapsed_ms
    return _mutate(chat_id, lambda c: c["messages"].append(message))


def add_event(chat_id, type, *, from_, to, reason, model=None) -> dict:
    """Registra um evento de fallback, passagem de contexto ou erro; devolve o chat atualizado."""
    if type not in EVENT_TYPES:
        raise ValueError("type deve ser 'fallback', 'handoff' ou 'error'")
    event = {"ts": _now(), "type": type, "from": from_, "to": to,
             "reason": reason}
    if model:   # troca de backend: o modelo que entrou (Épico 10, nível levado junto)
        event["model"] = _clip(model, 120)
    return _mutate(chat_id, lambda c: c["events"].append(event))


def _clip(value, size):
    return " ".join(str(value).split())[:size] if value is not None else None


def _subagent_event(card, ts) -> dict:
    """Cartão de subagente (evento `subagent` do stream) como vai para `events`: só os campos conhecidos, com tamanho
    limitado e `state` válido (valor estranho vira "failed"). "running" também é gravado (a resposta ainda corre: reabrir mostra
    o cartão); um "running" que sobrar de um servidor que morreu a tela mostra como "parado"."""
    if not isinstance(card, dict) or not isinstance(card.get("id"), str) or not card["id"].strip():
        raise ValueError("subagente precisa de id")
    state = card.get("state") if card.get("state") in SUBAGENT_STATES else "failed"
    steps = [{"label": _clip(s.get("label"), 200) or "", "ok": s.get("ok") if isinstance(s.get("ok"), bool) else None}
             for s in (card.get("steps") if isinstance(card.get("steps"), list) else []) if isinstance(s, dict)]
    event = {"ts": ts, "type": "subagent", "id": card["id"][:200],
             "parent": _clip(card.get("parent"), 200), "title": _clip(card.get("title"), 120) or "subagente",
             "backend": _clip(card.get("backend"), 80), "model": _clip(card.get("model"), 120), "state": state,
             "step": _clip(card.get("step"), 200) or "", "since": card.get("since") if isinstance(
                 card.get("since"), (int, float)) and not isinstance(card.get("since"), bool) else None,
             "steps": steps[-SUBAGENT_STEPS_MAX:]}
    if isinstance(card.get("text"), str) and card["text"].strip():
        event["text"] = card["text"].strip()[:SUBAGENT_TEXT_CHARS]
    if card.get("reason"):
        event["reason"] = _clip(card["reason"], 300)
    elapsed = card.get("elapsed_ms")
    if isinstance(elapsed, int) and not isinstance(elapsed, bool) and elapsed >= 0:
        event["elapsed_ms"] = elapsed
    if card.get("background") is True:
        event["background"] = True
    return event


def upsert_subagent(chat_id, card) -> dict:
    """Grava o cartão de um subagente nos `events` do chat (para aparecer ao reabrir). Um cartão por `id`: gravar de
    novo o mesmo `id` troca o conteúdo e mantém o `ts` do primeiro (a posição entre as mensagens não muda)."""
    new = _subagent_event(card, _now())

    def change(chat):
        for i, old in enumerate(chat["events"]):
            if old.get("type") == "subagent" and old.get("id") == new["id"]:
                new["ts"] = old.get("ts") or new["ts"]
                chat["events"][i] = new
                return
        chat["events"].append(new)

    return _mutate(chat_id, change)


def set_fields(chat_id, **fields) -> dict:
    """Muda campos permitidos (SETTABLE); qualquer outro nome é ValueError."""
    unknown = sorted(set(fields) - set(SETTABLE))
    if unknown:
        raise ValueError("campo não permitido: " + ", ".join(unknown))
    clean = {k: _VALIDATORS[k](v) for k, v in fields.items()}

    def change(chat):
        chat.update(clean)

    return _mutate(chat_id, change)


def update_memory(chat_id, **fields) -> dict:
    """Mescla `fields` em `chat["memory"]` (cria se faltar) de forma atômica; devolve o chat.
    Chave fora de MEMORY_KEYS é ValueError."""
    unknown = sorted(set(fields) - set(MEMORY_KEYS))
    if unknown:
        raise ValueError("memory: chave desconhecida '" + unknown[0] + "'")

    def change(chat):
        current = chat.get("memory")
        merged = dict(current) if isinstance(current, dict) else {}
        merged.update(fields)
        chat["memory"] = merged

    return _mutate(chat_id, change)


def history(chat: dict) -> list:
    """O que vai para o backend: [{role, content}], sem campos extras."""
    return [{"role": m["role"], "content": m["content"]}
            for m in chat["messages"]]
