"""Saldo da assinatura do Codex (Story 3.3): `codex app-server` -> `account/rateLimits/read`,
como medido no spike 0.2 §4.

O app-server fala JSON por linha no stdio (sem o campo `"jsonrpc"`). A leitura sobe um
processo próprio, faz `initialize` -> notificação `initialized` -> `account/rateLimits/read`,
casa cada resposta pelo `id` (notificações no meio são ignoradas), fecha o stdin e, se o
processo não sair sozinho, derruba a árvore DAQUELE PID (nunca por nome: o app desktop do
Codex também roda como codex.exe). Leitura de saldo nunca gasta cota; o método
`account/rateLimitResetCredit/consume`, que gasta crédito, NUNCA é chamado.

O formato do app-server é experimental (risco 8 do PRD): tudo fica neste módulo e qualquer
surpresa (executável ausente, prazo, linha que não é JSON, erro do servidor, formato novo) vira
`source: "desconhecido"` com uma `note` curta, sem número. Janela ausente/null não aparece
(nunca vira 0 %). Nada de `accountId`, ids de crédito ou e-mail sai daqui.

Cache em memória do processo (`CACHE_SECONDS`), com trava: o servidor é
`ThreadingHTTPServer` e dois pedidos juntos abrem um processo só. A falha também fica em
cache, para não martelar o app-server.
"""
import copy
import json
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import procs
from .backends import runtime
from .logsetup import get_logger

log = get_logger("quota_codex")

BACKEND_ID = "codex"
CACHE_SECONDS = 60
DEFAULT_TIMEOUT = 15
EXIT_WAIT_SECONDS = 3
CLIENT_INFO = {"name": "ai-cockpit", "title": "AI Cockpit", "version": "1.0"}
WINDOW_LABELS = {300: "5h", 10080: "7d"}

NOTE_NO_EXE = "desconhecido (Codex não encontrado)"
NOTE_TIMEOUT = "desconhecido (o Codex não respondeu a tempo)"
NOTE_CLOSED = "desconhecido (o Codex fechou sem responder)"
NOTE_FORMAT = "desconhecido (formato de resposta inesperado)"
NOTE_START = "desconhecido (não consegui abrir o Codex)"


class ReadError(Exception):
    """Falha da leitura; `str(exc)` é a `note` curta em PT (sem caminho nem segredo)."""


_lock = threading.Lock()
_cache = {}  # {"key": ..., "at": epoch, "value": dict}


def reset_cache():
    """Esquece a leitura em cache (testes e `status --refresh`)."""
    with _lock:
        _cache.clear()


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _command(exe):
    if exe is None:
        found = runtime.codex_exe()
        if not (Path(found).is_file() or shutil.which(found)):
            raise ReadError(NOTE_NO_EXE)
        exe = [found]
    elif isinstance(exe, (str, bytes)) or hasattr(exe, "__fspath__"):
        exe = [str(exe)]
    return [*exe, "app-server"]


# ---------------------------------------------------------------- protocolo

def _send(process, obj):
    try:
        process.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        process.stdin.flush()
    except (OSError, ValueError):
        raise ReadError(NOTE_CLOSED) from None


def _reader(stream, lines):
    try:
        for raw in stream:
            lines.put(raw)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(None)


def _await_response(lines, request_id, deadline):
    """Espera a resposta de `request_id`; ignora notificações e linhas que não são dele."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReadError(NOTE_TIMEOUT)
        try:
            raw = lines.get(timeout=remaining)
        except queue.Empty:
            raise ReadError(NOTE_TIMEOUT) from None
        if raw is None:
            raise ReadError(NOTE_CLOSED)
        try:
            msg = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue  # log/ruído do app-server: não é mensagem
        if not isinstance(msg, dict) or msg.get("id") != request_id or "method" in msg:
            continue
        if msg.get("error") is not None:
            raise ReadError("desconhecido (o Codex recusou a leitura)")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise ReadError(NOTE_FORMAT)
        return result


def _stop(process, job):
    """Fecha o stdin, espera a saída limpa e, se não vier, derruba a árvore do PID próprio."""
    try:
        process.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        process.wait(timeout=EXIT_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        procs.kill_tree(process.pid)
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=procs.KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("pid %s não saiu depois do kill", process.pid)
    if job is not None:  # KILL_ON_JOB_CLOSE: leva junto qualquer neto que sobrou
        procs._k32.TerminateJobObject(job, 1)
        procs._k32.CloseHandle(job)
    try:
        process.stdout.close()
    except (OSError, ValueError):
        pass


def _fetch(cmd, timeout):
    """Executa o protocolo e devolve o `result` de `account/rateLimits/read`."""
    kwargs = {"creationflags": procs.NO_WINDOW} if procs.IS_WINDOWS else {"start_new_session": True}
    try:
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, shell=False,
                                   env=runtime._env(), **kwargs)
    except OSError:
        raise ReadError(NOTE_START) from None
    job = procs._job_for(process) if procs.IS_WINDOWS else None
    lines = queue.Queue()
    threading.Thread(target=_reader, args=(process.stdout, lines), daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        _send(process, {"id": 1, "method": "initialize", "params": {"clientInfo": CLIENT_INFO}})
        _await_response(lines, 1, deadline)
        _send(process, {"method": "initialized"})
        _send(process, {"id": 2, "method": "account/rateLimits/read"})
        return _await_response(lines, 2, deadline)
    finally:
        _stop(process, job)


# ---------------------------------------------------------------- conversão

def _window(raw):
    """`{name, used_pct, resets_at}` de uma janela do app-server, ou None se ausente/inválida."""
    if not isinstance(raw, dict):
        return None
    used = _num(raw.get("usedPercent"))
    if used is None:
        return None
    mins = _num(raw.get("windowDurationMins"))
    if mins is None:
        name = "janela"
    else:
        mins = int(mins)
        name = WINDOW_LABELS.get(mins, f"{mins}min")
    return {"name": name, "used_pct": used, "resets_at": _num(raw.get("resetsAt"))}


def convert(result, read_at):
    """Resposta de `account/rateLimits/read` -> formato único do Épico 3."""
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise ReadError(NOTE_FORMAT)
    windows = [w for w in (_window(limits.get("primary")), _window(limits.get("secondary"))) if w]
    out = {"id": BACKEND_ID, "state": "ok", "source": "medido", "read_at": read_at,
           "windows": windows}
    if windows:
        top = max(windows, key=lambda w: w["used_pct"])
        out["used_pct"] = top["used_pct"]
        if top["resets_at"] is not None:
            out["resets_at"] = top["resets_at"]
    plan = limits.get("planType")
    if isinstance(plan, str) and plan:
        out["plan"] = plan
    if (limits.get("rateLimitReachedType") is not None or result.get("ordinaryUsageAllowed") is False
            or any(w["used_pct"] >= 100 for w in windows)):
        out["state"] = "cooldown"
    return out


def _unknown(note, read_at):
    return {"id": BACKEND_ID, "state": "ok", "source": "desconhecido", "read_at": read_at,
            "note": note}


# ---------------------------------------------------------------- API

def read(*, now=None, exe=None, timeout=DEFAULT_TIMEOUT):
    """Saldo do Codex no formato único do Épico 3 (`id: "codex"`), com cache de 60 s.

    `exe` = caminho (ou lista de argv) do Codex; sem ele usa a descoberta da produção.
    Nunca levanta: qualquer falha vira `source: "desconhecido"` (também em cache).
    """
    now = time.time() if now is None else now
    key = repr(exe)
    with _lock:
        cached = _cache.get("entry")
        if cached and cached["key"] == key and 0 <= now - cached["at"] < CACHE_SECONDS:
            return copy.deepcopy(cached["value"])
        try:
            value = convert(_fetch(_command(exe), timeout), int(now))
        except ReadError as exc:
            value = _unknown(str(exc), int(now))
        except Exception as exc:  # noqa: BLE001 - formato experimental: nunca derruba o status
            log.warning("leitura do Codex falhou: %s", type(exc).__name__)
            value = _unknown(NOTE_FORMAT, int(now))
        _cache["entry"] = {"key": key, "at": now, "value": value}
        return copy.deepcopy(value)
