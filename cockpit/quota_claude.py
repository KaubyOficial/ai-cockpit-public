"""Saldo da assinatura do Claude (Story 3.2): plano A do spike 0.1, o `rate_limit_event`
do `stream-json`.

O `ClaudeCodeBackend` (só o da assinatura, nunca o `claude_code_fcc`: ali o evento vem do
proxy) entrega cada `rate_limit_info` ao `Recorder`, que grava `data/claude-rate-limits.json`.
`read()` devolve o saldo no formato único do Épico 3 sem chamar nada (leitura de saldo nunca
gasta cota). Sem leitura recente o número fica, marcado `desconhecido` com a hora da última
leitura; nunca se inventa valor (NFR6).

`utilization` é FRAÇÃO de 0 a 1 (decidido pelo dono em 09/11, spike 0.1 §5): 0,12 = 12 %.
Janela ausente do evento não aparece (nunca vira 0 %); janela cujo `resetsAt` já passou é
descartada (o Claude Code também a solta depois do reset).

Story 10.6 (decisão 5.4 do Épico 10): o stream só dá saldo depois de uma mensagem. Por isso
há uma 2ª fonte, `claude -p "/usage"` (0 turnos, US$ 0, ~10 s), lida em segundo plano por
`UsageReader` quando a leitura tem mais de 15 min. Sai no mesmo arquivo com `source: "usage"`
(o stream grava `source: "stream"`); a leitura mais nova vence. Texto que o parser não
reconhece vira "desconhecido" + o motivo + o texto cru; número nunca é chutado.
"""
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import paths
from .logsetup import get_logger

log = get_logger("quota_claude")

FILE_NAME = "claude-rate-limits.json"
FRESH_SECONDS = 900
BACKEND_ID = "claude_code"
WINDOW_LABELS = {"five_hour": "5h", "seven_day": "7d"}
NOTE_NO_READING = "desconhecido (nenhuma leitura ainda — abra um chat com Claude Code)"


def file_path():
    return paths.data_dir() / FILE_NAME


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _windows_of(info):
    """{nome: {utilization, resetsAt, status}} do `rate_limit_info`; ignora o que não é número."""
    raw = info.get("unifiedWindows")
    out = {}
    if not isinstance(raw, dict):
        return out
    for name, win in raw.items():
        if not isinstance(win, dict):
            continue
        used = _num(win.get("utilization"))
        if used is None:
            continue
        out[str(name)] = {"utilization": used, "resetsAt": _num(win.get("resetsAt")),
                          "status": win.get("status")}
    return out


SOURCE_STREAM = "stream"
SOURCE_USAGE = "usage"


def build_record(info, read_at, windows=None):
    """Conteúdo do arquivo para um `rate_limit_info`; `windows` = janelas já vistas no stream."""
    merged = dict(windows or {})
    merged.update(_windows_of(info))
    return {"read_at": read_at, "source": SOURCE_STREAM, "status": info.get("status"),
            "rateLimitType": info.get("rateLimitType"), "resetsAt": _num(info.get("resetsAt")),
            "windows": merged}


def write_record(record, path=None):
    """Grava atômico (temp + os.replace, bytes UTF-8). Nunca levanta: falha vira aviso no log."""
    target = Path(path) if path is not None else file_path()
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
        return True
    except Exception as exc:  # noqa: BLE001 - gravar o saldo não pode derrubar o chat
        log.warning("não gravei %s: %s: %s", target, type(exc).__name__, exc)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


class Recorder:
    """Uma por chamada ao Claude Code: junta as janelas dos eventos do stream e grava."""

    def __init__(self, path=None, clock=time.time):
        self.path = path
        self.clock = clock
        self.windows = {}

    def feed(self, info):
        if not isinstance(info, dict):
            return
        record = build_record(info, int(self.clock()), self.windows)
        self.windows = record["windows"]
        write_record(record, self.path)


def _hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


def _unknown(note, read_at=None):
    out = {"id": BACKEND_ID, "state": "ok", "source": "desconhecido", "read_at": read_at,
           "note": note}
    return out


def _decorate(out, raw, now):
    """Campos da Story 10.6 em toda resposta de `read()`: de onde veio a leitura, se há uma
    em andamento e, se a última tentativa do /usage falhou depois da leitura boa, o motivo."""
    source = raw.get("source") if isinstance(raw, dict) else None
    if out.get("read_at") is not None:
        out["read_source"] = source if source in (SOURCE_STREAM, SOURCE_USAGE) else SOURCE_STREAM
        label = "/usage" if out["read_source"] == SOURCE_USAGE else "stream"
        out["read_label"] = f"lido do {label} {_hhmm(out['read_at'])}"
    out["reading"] = usage_reader.reading
    failure = usage_reader.failure
    if failure and (out.get("read_at") is None or failure["at"] > out["read_at"]):
        out["error"] = failure["reason"]
        if failure.get("raw"):
            out["raw"] = failure["raw"]
        if out["source"] == "desconhecido":
            out["note"] = f"desconhecido ({failure['reason']})"
    return out


def read(*, now=None, path=None):
    """Saldo do Claude no formato único do Épico 3 (`id: "claude_code"`), mais `read_source`
    ("stream"|"usage"), `read_label` ("lido do /usage 00:12"), `reading` (leitura em andamento)
    e, quando a última tentativa do /usage falhou, `error` (+ `raw`, o texto cru). Não chama nada."""
    now = time.time() if now is None else now
    out, raw = _read_file(now, path)
    return _decorate(out, raw, now)


def _read_file(now, path):
    """(entrada, conteúdo do arquivo ou None)."""
    target = Path(path) if path is not None else file_path()
    try:
        raw = json.loads(target.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return _unknown(NOTE_NO_READING), None
    except (OSError, ValueError):
        log.warning("%s ilegível; saldo do Claude fica desconhecido", target)
        return _unknown(NOTE_NO_READING), None
    read_at = _num(raw.get("read_at")) if isinstance(raw, dict) else None
    if read_at is None:
        return _unknown(NOTE_NO_READING), None

    windows = []
    stored = raw.get("windows") if isinstance(raw.get("windows"), dict) else {}
    for name, win in stored.items():
        if not isinstance(win, dict):
            continue
        used = _num(win.get("utilization"))
        resets = _num(win.get("resetsAt"))
        if used is None or (resets is not None and resets <= now):
            continue
        windows.append({"name": WINDOW_LABELS.get(name, name), "used_pct": round(used * 100, 1),
                        "resets_at": resets})

    fresh = 0 <= now - read_at <= FRESH_SECONDS
    out = {"id": BACKEND_ID, "state": "ok", "source": "medido" if fresh else "desconhecido",
           "read_at": read_at, "windows": windows}
    if not fresh:
        out["note"] = f"desconhecido (última leitura {_hhmm(read_at)})"
    if windows:
        top = max(windows, key=lambda w: w["used_pct"])
        out["used_pct"] = top["used_pct"]
        out["resets_at"] = top["resets_at"]
    status = raw.get("status")
    resets_top = _num(raw.get("resetsAt"))
    if status is not None and status != "allowed" and resets_top is not None and resets_top > now:
        out["state"] = "cooldown"
        out.setdefault("resets_at", resets_top)
    return out, raw


# ============================================================================ /usage (Story 10.6)

USAGE_PROMPT = "/usage"
USAGE_TIMEOUT_SECONDS = 60       # medido ~9-12 s; folga grande e a árvore morre pelo PID
USAGE_FAIL_RETRY_SECONDS = 300   # depois de uma falha, o poll não relança antes disso
USAGE_MIN_SPACING_SECONDS = 60   # nem com pedido explícito (◔ aberto) se relança em menos
USAGE_RAW_MAX = 4000
USAGE_TAG = "claude-usage"
USAGE_SETTINGS = json.dumps({"disableAllHooks": True})

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_WINDOW_LINE = re.compile(
    r"^\s*current\s+(session|week|5[- ]?hours?|5h)(?:\s+window)?\s*(?:\(([^)]*)\))?\s*:\s*(\d+(?:[.,]\d+)?)\s*%\s*used"
    r"(?:\s*[·•|,;-]+\s*resets?\s+(.*?))?\s*$", re.I)
_LIMIT_LINE = re.compile(
    r"(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+)?limit|limit\s+reached", re.I)
_RESETS_IN_LINE = re.compile(r"resets?\s+(.*?)\s*$", re.I)
_CLOCK = re.compile(
    r"^(?:(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s*)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ap>am|pm)\s*(?:\((?P<tz>[^)]+)\))?\s*$", re.I)
_RELATIVE = re.compile(
    r"^in\s+(?:(\d+)\s*d(?:ays?)?)?\s*(?:(\d+)\s*h(?:ours?|rs?)?)?\s*(?:(\d+)\s*m(?:in(?:ute)?s?)?)?\s*$", re.I)


class UsageUnknown(Exception):
    """O texto do `/usage` não tem o formato conhecido (ou a leitura não pode ser usada).
    `raw` = o texto cru (cortado) para a tela mostrar."""

    def __init__(self, message, raw=None):
        super().__init__(message)
        self.raw = raw


def _clip(text, size=USAGE_RAW_MAX):
    text = str(text or "").strip()
    return text if len(text) <= size else text[:size] + "…"


def _zone(name):
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name.strip())
    except Exception:  # noqa: BLE001 - tzdata ausente ou nome estranho: cai na hora local
        return None


def parse_reset(text, now):
    """Epoch (s) de "Nov 14, 8pm (America/Sao_Paulo)", "3:30pm (UTC)" ou "in 2h 5m"; None se não entende.
    Sem data = a próxima vez que o relógio marca essa hora; com data sem ano = o ano em que cai no futuro."""
    text = (text or "").strip().rstrip(".")
    rel = _RELATIVE.match(text)
    if rel and any(rel.groups()):
        days, hours, minutes = (int(g) if g else 0 for g in rel.groups())
        return int(now + days * 86400 + hours * 3600 + minutes * 60)
    m = _CLOCK.match(text)
    if not m:
        return None
    hour, minute = int(m["hour"]), int(m["min"] or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return None
    hour = hour % 12 + (12 if m["ap"].lower() == "pm" else 0)
    tz = _zone(m["tz"])
    here = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now).astimezone()
    try:
        if m["mon"]:
            month = _MONTHS.get(m["mon"].lower())
            if month is None:
                return None
            at = here.replace(month=month, day=int(m["day"]), hour=hour, minute=minute, second=0, microsecond=0)
            if at < here - timedelta(days=1):
                at = at.replace(year=at.year + 1)
        else:
            at = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at <= here:
                at += timedelta(days=1)
    except ValueError:
        return None
    return int(at.timestamp())


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _window_key(kind, qualifier):
    if kind.lower() != "week":
        return "five_hour"
    qualifier = (qualifier or "").strip()
    if not qualifier or re.fullmatch(r"all\s+models?", qualifier, re.I):
        return "seven_day"
    return "seven_day_" + _slug(qualifier)


def parse_usage(text, now=None):
    """Texto do `/usage` -> registro do arquivo (`source: "usage"`). Levanta `UsageUnknown` com o motivo.

    Lê `Current week (all models): N% used · resets Nov 14, 8pm (America/Sao_Paulo)` (-> `seven_day`),
    a janela de 5 h quando vier (`Current session: ...` -> `five_hour`), semanas por modelo
    (`seven_day_<modelo>`) e a frase de limite atingido. `utilization` fica em fração (N/100).
    Janela cuja hora de volta não foi entendida entra com `resetsAt: null` (nunca inventa hora)."""
    now = time.time() if now is None else now
    windows, limit_reset, limit_hit = {}, None, False
    for line in str(text or "").splitlines():
        m = _WINDOW_LINE.match(line)
        if m:
            used = float(m.group(3).replace(",", "."))
            if not 0 <= used <= 100:
                raise UsageUnknown(f"porcentagem fora de 0-100 no /usage: {used:g}%")
            key = _window_key(m.group(1), m.group(2))
            if key in windows:
                continue
            resets = parse_reset(m.group(4), now) if m.group(4) else None
            windows[key] = {"utilization": round(used / 100, 4), "resetsAt": resets,
                            "status": "rejected" if used >= 100 else "allowed"}
        elif _LIMIT_LINE.search(line):
            limit_hit = True
            r = _RESETS_IN_LINE.search(line)
            if r and limit_reset is None:
                limit_reset = parse_reset(r.group(1), now)
    if limit_hit and not windows and limit_reset is None:
        raise UsageUnknown("o /usage diz que o limite foi atingido, mas sem hora de volta que eu entenda")
    if not windows and not limit_hit:
        raise UsageUnknown("formato do /usage desconhecido (nenhuma linha 'Current week/session: N% used')")
    rejected = limit_hit or any(w["status"] == "rejected" for w in windows.values())
    top_type = "seven_day" if "seven_day" in windows else (next(iter(windows)) if windows else None)
    top_reset = windows[top_type]["resetsAt"] if top_type else None
    if rejected and limit_reset is not None:
        top_reset = limit_reset
    return {"read_at": int(now), "source": SOURCE_USAGE, "status": "rejected" if rejected else "allowed",
            "rateLimitType": top_type, "resetsAt": top_reset, "windows": windows}


def usage_command(exe):
    """argv do `claude -p "/usage"`: o prompt vai pelo stdin; sem MCP (`--strict-mcp-config`), sem
    hooks (`disableAllHooks`: nada de sessão no ai-memory) e sem gravar sessão em disco."""
    return [*exe, "-p", "--strict-mcp-config", "--no-session-persistence",
            "--output-format", "json", "--settings", USAGE_SETTINGS]


def _default_runner(cmd, env, cwd, timeout):
    """(returncode, stdout, stderr). Estourou o prazo = a árvore daquele PID morre (Job Object) e
    levanta TimeoutError."""
    from . import procs
    with procs.CliRun(cmd, input_text=USAGE_PROMPT, cwd=cwd, env=env, timeout=timeout, tag=USAGE_TAG) as run:
        out = "".join(run.lines())
        return run.returncode, out, run.stderr


def interpret_output(stdout, now=None):
    """Saída `--output-format json` do `claude -p "/usage"` -> (registro, info) ou `UsageUnknown`.
    Recusa a leitura se ela chegou ao modelo (custo > 0 ou turnos > 0): aí o texto é resposta do
    modelo, não do /usage. `info` = {cost_usd, duration_ms}."""
    try:
        data = json.loads(stdout)
    except ValueError:
        raise UsageUnknown("saída do claude não é JSON", raw=_clip(stdout)) from None
    if not isinstance(data, dict):
        raise UsageUnknown("saída do claude não é um objeto JSON", raw=_clip(stdout))
    text = data.get("result") if isinstance(data.get("result"), str) else ""
    cost = data.get("total_cost_usd")
    turns = data.get("num_turns")
    if data.get("is_error"):
        raise UsageUnknown("o claude devolveu erro: " + (_clip(text, 200) or "sem texto"), raw=_clip(text))
    if (isinstance(cost, (int, float)) and cost > 0) or (isinstance(turns, (int, float)) and turns > 0):
        raise UsageUnknown(f"o /usage chegou ao modelo (custo US$ {cost}, {turns} turnos); leitura descartada",
                           raw=_clip(text))
    try:
        record = parse_usage(text, now)
    except UsageUnknown as exc:
        raise UsageUnknown(str(exc), raw=_clip(text)) from None
    return record, {"cost_usd": cost if isinstance(cost, (int, float)) else None,
                    "duration_ms": data.get("duration_ms")}


class UsageReader:
    """Leitura do `/usage` em segundo plano, nunca duas ao mesmo tempo (trava + flag `reading`).

    `maybe_refresh(backend)` decide e dispara; devolve se começou uma leitura. Quem chama (o
    `/api/status` do servidor) não espera: a resposta já sai com `reading: true` e a última leitura.
    `runner(cmd, env, cwd, timeout)` e `clock` são trocáveis nos testes; `enabled=False` desliga o gatilho."""

    def __init__(self, runner=None, clock=time.time):
        self.runner = runner or _default_runner
        self.clock = clock
        self.enabled = True
        self.timeout = USAGE_TIMEOUT_SECONDS
        self._lock = threading.Lock()
        self._reading = False
        self._thread = None
        self.failure = None        # {"reason", "raw", "at"} da última tentativa, se falhou
        self.last_attempt = None   # epoch em que a última tentativa começou
        self.last_info = None      # {"cost_usd", "duration_ms"} da última leitura boa
        self.runs = 0

    @property
    def reading(self):
        return self._reading

    def wait(self, timeout=None):
        """Espera a leitura em andamento (testes). True se terminou."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return not self._reading

    def _should_run(self, now, path, explicit):
        try:
            raw = json.loads(Path(path).read_bytes().decode("utf-8"))
            read_at = _num(raw.get("read_at")) if isinstance(raw, dict) else None
        except (OSError, ValueError):
            read_at = None
        if read_at is not None and 0 <= now - read_at <= FRESH_SECONDS:
            return False
        if self.last_attempt is not None:
            wait = USAGE_FAIL_RETRY_SECONDS if (self.failure and not explicit) else USAGE_MIN_SPACING_SECONDS
            if 0 <= now - self.last_attempt < wait:
                return False
        return True

    def maybe_refresh(self, backend, *, explicit=False, path=None):
        """Dispara a leitura se: ligada, `backend` achou o executável, nenhuma em andamento e a última
        leitura boa tem mais de 15 min. `explicit` (◔ aberto/`/usage` digitado) ignora o recuo de 5 min
        depois de falha; o intervalo mínimo de 60 s entre tentativas vale sempre."""
        if not self.enabled or backend is None or not getattr(backend, "enabled", True):
            return False
        target = Path(path) if path is not None else file_path()
        with self._lock:
            if self._reading:
                return False
            now = self.clock()
            if not self._should_run(now, target, explicit):
                return False
            exe = backend.executable()
            if not exe:
                return False
            self._reading = True
            self.last_attempt = now
            self.runs += 1
            thread = threading.Thread(target=self._work, args=(exe, backend.environment(), target),
                                      name="claude-usage", daemon=True)
            self._thread = thread
        thread.start()
        return True

    def _work(self, exe, env, target):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            rc, out, err = self.runner(usage_command(exe), env, target.parent, self.timeout)
            if rc:
                raise UsageUnknown(f"claude saiu com código {rc}", raw=_clip(err or out))
            record, info = interpret_output(out, self.clock())
            if not write_record(record, target):
                raise UsageUnknown("não consegui gravar o arquivo do saldo")
            self.failure = None
            self.last_info = info
            log.info("saldo do Claude lido do /usage (custo %s)", info.get("cost_usd"))
        except UsageUnknown as exc:
            self._fail(str(exc), exc.raw)
        except TimeoutError:
            self._fail(f"o /usage passou de {self.timeout}s e foi encerrado")
        except Exception as exc:  # noqa: BLE001 - a leitura em segundo plano nunca derruba o servidor
            self._fail(f"leitura do /usage falhou ({type(exc).__name__})")
        finally:
            self._reading = False

    def _fail(self, reason, raw=None):
        self.failure = {"reason": reason, "raw": raw, "at": self.clock()}
        log.warning("leitura do /usage falhou: %s", reason)


usage_reader = UsageReader()
