"""Saldo dos backends HTTP, grátis e pagos (Story 3.1).

Conta o que cada backend gastou HOJE (dia UTC, o mesmo da camada `ai_fallback`) lendo o
estado compartilhado com a produção, só leitura, sem nunca gastar cota para "descobrir"
saldo:

- `token_ledger` por `token_group` (o id da rota; para `api`, o grupo do modelo);
- `extra_usage` por provedor (onde a produção grava o gasto de gemini/groq), se existir;
- `cooldown` (a mesma tabela que `Backend.available()` e a produção respeitam).

Cada entrada tem o formato único do Épico 03 (§4.1) mais `limit_requests_today`, `note`
e, em cooldown, `cooldown_until`. Datas no JSON são epoch em segundos. Número que não
foi medido não aparece: o estado vira `source: "desconhecido"` com a razão em `note`.
"""
import os
import sqlite3
import time
from pathlib import Path

from . import backends as _backends
from . import keys, quota_claude, quota_codex

STATES = ("ok", "cooldown", "no_key", "off", "paid_off")
SOURCE_LOCAL = "local"
SOURCE_UNKNOWN = "desconhecido"

BRASILIA_OFFSET = -3 * 3600
MINUS = "−"  # sinal de menos tipográfico, o mesmo em todo texto de fuso

_runtime = _backends.runtime


# ----------------------------------------------------------------------------- hora

def _tz_label(tm):
    """"Brasília, UTC−03:00" (offset −3 h) ou "UTC±HH:MM" (qualquer outro)."""
    offset = tm.tm_gmtoff or 0
    sign = MINUS if offset < 0 else "+"
    minutes = abs(offset) // 60
    utc = f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"
    return f"Brasília, {utc}" if offset == BRASILIA_OFFSET else utc


def fmt_local(epoch, now=None):
    """Hora local da máquina com o fuso escrito: "HH:MM (Brasília, UTC−03:00)"; se a
    data não é a de hoje, "dd/mm HH:MM (...)". Fora de −3 h, só "(UTC±HH:MM)"."""
    tm = time.localtime(epoch)
    today = time.localtime(time.time() if now is None else now)
    same_day = (tm.tm_year, tm.tm_mon, tm.tm_mday) == (today.tm_year, today.tm_mon, today.tm_mday)
    clock = f"{tm.tm_hour:02d}:{tm.tm_min:02d}"
    stamp = clock if same_day else f"{tm.tm_mday:02d}/{tm.tm_mon:02d} {clock}"
    return f"{stamp} ({_tz_label(tm)})"


# ----------------------------------------------------------------------------- estado

def state_dir():
    """Pasta do estado da camada (mesma regra do `runtime._db`)."""
    override = os.environ.get("AI_FALLBACK_STATE_DIR")
    return Path(override) if override else Path(_runtime.ROOT) / "state"


def open_readonly(path=None):
    """Conexão SOMENTE LEITURA ao `runtime.sqlite3`; None se o arquivo não existe ou
    não abre. Nunca cria arquivo nem tabela."""
    db = Path(path) if path is not None else state_dir() / "runtime.sqlite3"
    if not db.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def utc_day(now):
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def next_utc_midnight(now):
    return (int(now) // 86400 + 1) * 86400


def _table_exists(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _usage(con, table, column, value, day):
    """(tokens, pedidos) do dia em `table` onde `column`=`value`; None se a tabela falta."""
    if not _table_exists(con, table):
        return None
    tokens, requests = con.execute(
        f"SELECT COALESCE(SUM(COALESCE(actual,reserved)),0), COUNT(*) FROM {table} "
        f"WHERE day=? AND {column}=?", (day, value)).fetchone()
    return int(tokens), int(requests)


def _cooldown_until(con, cooldown_id, now):
    """Fim da pausa (epoch) se ainda vale em `now`; None caso contrário ou sem tabela."""
    if not _table_exists(con, "cooldown"):
        return None
    row = con.execute("SELECT until FROM cooldown WHERE provider=?", (cooldown_id,)).fetchone()
    return row[0] if row and row[0] is not None and row[0] > now else None


def _key_configured(backend):
    if hasattr(backend, "key_status"):
        return bool(backend.key_status()["configured"])
    return bool(keys.describe_key(backend.id, backend.cfg)["configured"])


def _route(backend):
    """(grupo do ledger, teto de tokens, teto de pedidos, nota sobre o teto, usa extra_usage).
    Levanta ValueError se o modelo pago não tem grupo de teto."""
    if backend.id == "anthropic":
        return "anthropic", None, None, "pago por token, sem teto diário", False
    if backend.id == "api":
        group, limit = _runtime.token_group(backend.model)
        return (group, limit, None,
                f"teto do grupo {group}, compartilhado por todos os modelos do grupo", False)
    limit_tokens = backend.cfg.get("daily_tokens")
    limit_requests = backend.cfg.get("daily_requests")
    note = None if (limit_tokens or limit_requests) else "teto não publicado"
    return backend.cooldown_id, limit_tokens, limit_requests, note, True


def _pct(used, limit):
    return used / limit * 100 if limit else None


def _join(*parts):
    text = " · ".join(p for p in parts if p)
    return text or None


def _status(backend, con, now, paid):
    entry = {"id": backend.id, "state": "ok", "source": SOURCE_UNKNOWN, "read_at": now}
    notes = []
    if not backend.enabled:
        entry["state"] = "off"
    elif not _key_configured(backend):
        entry["state"] = "no_key"

    cooldown = None
    if con is not None and entry["state"] == "ok":
        try:
            cooldown = _cooldown_until(con, backend.cooldown_id, now)
        except sqlite3.Error:
            cooldown = None
    if cooldown is not None:
        entry["state"] = "cooldown"
        entry["cooldown_until"] = cooldown
        notes.append(f"volta {fmt_local(cooldown, now)}")
    elif entry["state"] == "ok" and backend.paid and not paid:
        entry["state"] = "paid_off"

    try:
        group, limit_tokens, limit_requests, limit_note, with_extra = _route(backend)
    except ValueError as exc:
        notes.append(f"gasto desconhecido: {exc}")
        entry["note"] = _join(*notes)
        return entry
    except _backends.Unavailable:
        notes.append("gasto desconhecido: modelo sem grupo de teto")
        entry["note"] = _join(*notes)
        return entry

    if con is None:
        notes.append("gasto desconhecido: estado da camada ilegível ou inexistente")
        entry["note"] = _join(*notes)
        return entry

    day = utc_day(now)
    try:
        ledger = _usage(con, "token_ledger", "token_group", group, day)
        extra = _usage(con, "extra_usage", "provider", backend.id, day) if with_extra else None
    except sqlite3.Error as exc:
        notes.append(f"gasto desconhecido: ledger ilegível ({type(exc).__name__})")
        entry["note"] = _join(*notes)
        return entry
    if ledger is None:
        notes.append("gasto desconhecido: ledger sem tabela")
        entry["note"] = _join(*notes)
        return entry

    tokens, requests = ledger
    if extra is not None:
        tokens += extra[0]
        requests += extra[1]
    entry.update(source=SOURCE_LOCAL, used_tokens_today=tokens, used_requests_today=requests,
                 limit_tokens_today=limit_tokens, limit_requests_today=limit_requests,
                 resets_at=next_utc_midnight(now))
    pcts = [p for p in (_pct(tokens, limit_tokens), _pct(requests, limit_requests)) if p is not None]
    if pcts:
        entry["used_pct"] = max(pcts)
    notes.append(limit_note)
    entry["note"] = _join(*notes)
    return entry


def ledger_status(backend_id, cfg, *, con=None, now=None, paid=False):
    """Uma entrada de saldo para um backend `kind: "http"` (grátis ou pago)."""
    now = time.time() if now is None else now
    backend = _backends.make_backend(backend_id, cfg)
    if backend.kind != "http":
        raise ValueError(f"backend '{backend_id}' não é HTTP")
    own = con is None
    con = open_readonly() if own else con
    try:
        return _status(backend, con, now, paid)
    finally:
        if own and con is not None:
            con.close()


def _ordered(config, backends):
    ids = [b for b in config.get("order", []) if b in backends]
    return [backends[b] for b in ids + [b for b in backends if b not in ids]]


def http_statuses(config, backends, *, paid=False, con=None, now=None):
    """Entradas de todos os backends HTTP, na ordem da config (`order`, depois o resto).
    `backends` = {id: Backend} (de `load_backends`); `paid=True` liga os pagos."""
    now = time.time() if now is None else now
    http = [b for b in _ordered(config, backends) if b.kind == "http" and b.id not in _SUBSCRIPTION]
    own = con is None
    con = open_readonly() if own else con
    try:
        return [_status(b, con, now, paid) for b in http]
    finally:
        if own and con is not None:
            con.close()


# ----------------------------------------------------------------------------- todos

FCC_AGENT_NOTE = "proxy FCC sem contador de cota"
# id do backend -> leitor de saldo (assinaturas). `claude_code_fcc` não tem saldo próprio.
_SUBSCRIPTION = {"claude_code": lambda now: quota_claude.read(now=now),
                 "codex": lambda now: quota_codex.read(now=now),
                 "claude_code_fcc": None}


def _unknown_entry(backend_id, now, note):
    return {"id": backend_id, "state": "ok", "source": SOURCE_UNKNOWN, "read_at": now, "note": note}


def _subscription_status(backend, con, now):
    """Assinaturas e agente FCC: off > no_key (executável não achado) > cooldown > leitura."""
    bid = backend.id
    if not backend.enabled:
        return {**_unknown_entry(bid, now, None), "state": "off"}
    find = getattr(backend, "executable", None)
    if find is not None and not find():
        return {**_unknown_entry(bid, now, backend.missing_reason()), "state": "no_key"}
    reader = _SUBSCRIPTION[bid]
    if reader is None:
        entry = _unknown_entry(bid, now, FCC_AGENT_NOTE)
    else:
        try:
            entry = dict(reader(now))
        except Exception as exc:  # noqa: BLE001 - um leitor ruim não derruba o status
            entry = _unknown_entry(bid, now, f"leitura falhou ({type(exc).__name__})")
    entry["id"] = bid
    until = None
    if con is not None:
        try:
            until = _cooldown_until(con, backend.cooldown_id, now)
        except sqlite3.Error:
            until = None
    if until is not None:
        entry["state"] = "cooldown"
        entry["cooldown_until"] = until
        entry["note"] = _join(f"volta {fmt_local(until, now)}", entry.get("note"))
    return entry


def status_all(config, backends, *, paid=False, now=None, con=None):
    """Uma entrada por backend da config: `order`, depois o resto (HTTP e CLI)."""
    now = time.time() if now is None else now
    own = con is None
    con = open_readonly() if own else con
    try:
        out = []
        for backend in _ordered(config, backends):
            if backend.id in _SUBSCRIPTION:
                out.append(_subscription_status(backend, con, now))
            elif backend.kind == "http":
                out.append(_status(backend, con, now, paid))
            else:
                out.append({**_unknown_entry(backend.id, now, "sem leitor de saldo"),
                            **({"state": "off"} if not backend.enabled else {})})
        return out
    finally:
        if own and con is not None:
            con.close()


# ----------------------------------------------------------------------------- tabela

HEADERS = ("backend", "estado", "usado", "renova", "obs")


def _num(n):
    return f"{n:,}".replace(",", ".")


def _fmt_pct(p):
    return f"{round(p, 1):g}%"


def _hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


def format_used(entry):
    """Texto da coluna "usado" (nunca um número que não foi medido)."""
    if entry.get("source") == SOURCE_UNKNOWN:
        if "windows" in entry and entry.get("read_at"):  # houve uma leitura boa, hoje velha
            return f"desconhecido (última leitura {_hhmm(entry['read_at'])})"
        return "desconhecido"
    windows = entry.get("windows")
    if windows:
        return " · ".join(f"{w['name']} {_fmt_pct(w['used_pct'])}" for w in windows)
    if "used_tokens_today" not in entry:
        return "-"
    parts = []
    tokens, limit = entry["used_tokens_today"], entry.get("limit_tokens_today")
    parts.append(f"{_num(tokens)}/{_num(limit)} tok" if limit else f"{_num(tokens)} tok")
    requests, limit_r = entry.get("used_requests_today"), entry.get("limit_requests_today")
    if requests is not None:
        parts.append(f"{requests}/{limit_r} ped" if limit_r else f"{requests} ped")
    text = " · ".join(parts)
    if entry.get("used_pct") is not None:
        text += f" ({_fmt_pct(entry['used_pct'])})"
    elif not (entry.get("limit_tokens_today") or entry.get("limit_requests_today")):
        text += " · sem teto"
    return text


def format_table(entries, now=None):
    """Tabela de texto alinhada: backend · estado · usado · renova · obs."""
    rows = [HEADERS]
    for e in entries:
        renews = fmt_local(e["resets_at"], now) if e.get("resets_at") else "-"
        extra = [e.get("note"), "lendo…" if e.get("reading") else None, e.get("read_label")]
        rows.append((e["id"], e["state"], format_used(e), renews, " · ".join(x for x in extra if x)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(HEADERS))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    lines.insert(1, "  ".join("-" * w for w in widths).rstrip())
    return "\n".join(lines)
