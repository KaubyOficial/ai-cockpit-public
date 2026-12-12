"""ai-memory como memória compartilhada do AI Cockpit (Story 4.1).

O ai-memory (MIT, programa separado, instalado por `scripts/instalar-ai-memory.ps1`) guarda a
memória entre as conversas. Fatos MEDIDOS contra o ai-memory real que
este módulo segue:

- `ai-memory serve --transport http --enable-api` escuta `127.0.0.1:49374`; a saúde é
  `GET /healthz` -> 200 `{"status": "ok"}` (`/health` é 404). Todas as outras rotas exigem
  `Authorization: Bearer <conteúdo de %LOCALAPPDATA%\\ai-memory\\auth-tokens\\default>`.
- A chave do resumidor principal (openai-compat) SÓ vem da variável `LLM_API_KEY`
  (`llm_api_key_env` no `config.toml` é ignorado em silêncio); a do fallback Gemini vem de
  `GEMINI_API_KEY` (`api_key_env` do `[[llm_fallbacks]]`). Aqui as duas saem de `~\\.secrets`
  (`groq.key`, `gemini.key`: o ARQUIVO vence a variável) e vivem só no ambiente do processo do
  servidor; nada vai ao `config.toml`, ao registro ou ao log.
- `ai-memory setup` NÃO é chamado aqui (grava no registro e nos hooks reais; é a Story 4.2).

Quem sobe o servidor é registrado em `data/memory.json` (PID + instante de criação do
processo), como no FCC. `stop` só derruba o servidor que o cockpit subiu: um ai-memory que já
estava no ar (do dono, do `setup`) aparece como `externo` e não é tocado. Servidor fora do ar
nunca trava o cockpit: quem consome (`healthy`) recebe False e segue sem memória.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import keys, paths, procs
from .fcc import port_in_use
from .logsetup import get_logger

log = get_logger("memory")

DEFAULT_BASE_URL = "http://127.0.0.1:49374"
DEFAULT_EXE = "%LOCALAPPDATA%\\Programs\\ai-memory\\ai-memory.exe"
HEALTH_TIMEOUT = 1.0             # `healthy()` não pode travar a tela
START_TIMEOUT = 120              # a 1ª subida baixa o modelo de embeddings local
STOP_TIMEOUT = 15
STATE_FILE = "memory.json"
LOG_TAIL = 600
SERVE_ARGS = ["serve", "--transport", "http", "--enable-api"]
LLM_KEY_ID, LLM_KEY_ENV = "groq", "LLM_API_KEY"                  # resumidor principal
FALLBACK_KEY_ID, FALLBACK_KEY_ENV = "gemini", "GEMINI_API_KEY"   # `[[llm_fallbacks]]`
LOOPBACK = ("127.0.0.1", "localhost", "::1")

STATE_OK, STATE_EXTERNAL, STATE_DOWN, STATE_ERROR = "ok", "externo", "desligado", "erro"
REASON_DOWN = "memória desligada"

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


class MemoryServerError(RuntimeError):
    """Falha de subida/parada, com mensagem pronta para a tela."""


# ---------------------------------------------------------------- configuração

class Settings:
    """Como subir o ai-memory. Vem do bloco `memory` da config (padrões acima)."""

    def __init__(self, cfg=None):
        cfg = dict(cfg or {})
        self.base_url = (cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        parsed = urlparse(self.base_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 49374
        self.exe = os.path.expandvars(cfg.get("exe") or DEFAULT_EXE)

    @classmethod
    def from_config(cls, config):
        return cls((config or {}).get("memory") or {})


def data_dir():
    """Pasta de dados do ai-memory (`%LOCALAPPDATA%\\ai-memory`): config, db, token."""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "ai-memory"


def token():
    """Token Bearer do ai-memory (`auth-tokens\\default`), ou None se o arquivo não existe,
    está vazio ou ilegível. Só para quem vai chamar o servidor; nunca vai a log nem a tela."""
    try:
        raw = (data_dir() / "auth-tokens" / "default").read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    return raw.strip() or None


# ---------------------------------------------------------------- saúde

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 nunca por proxy


def healthy(base_url=DEFAULT_BASE_URL, timeout=HEALTH_TIMEOUT):
    """True se `GET <base_url>/healthz` responde 200 `{"status": "ok"}`. Nunca levanta."""
    base = (base_url or DEFAULT_BASE_URL).rstrip("/")
    try:
        with _opener.open(urllib.request.Request(base + "/healthz"), timeout=timeout) as response:
            return response.status == 200 and json.load(response).get("status") == "ok"
    except Exception:  # noqa: BLE001 - qualquer falha = não está no ar
        return False


# ---------------------------------------------------------------- registro do que o cockpit subiu

def state_path():
    return paths.data_dir() / STATE_FILE


def read_state():
    """{pid, created, port, started_at} do ai-memory que o cockpit subiu, ou None."""
    try:
        data = json.loads(state_path().read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
        return None
    return data


def write_state(data):
    paths.ensure_dirs()
    state_path().write_bytes(json.dumps(data, indent=2).encode("utf-8"))


def clear_state():
    try:
        state_path().unlink()
    except OSError:
        pass


def own_pid():
    """PID do ai-memory subido pelo cockpit e ainda vivo (mesmo PID, mesmo instante de
    criação), ou None. Registro velho (processo morto ou PID reaproveitado) é apagado."""
    state = read_state()
    if state is None:
        return None
    created = procs.start_time(state["pid"])
    if created is not None and created == state.get("created"):
        return state["pid"]
    clear_state()
    return None


def executable(settings=None):
    """argv que inicia o `ai-memory.exe`, ou None se o arquivo não existe. Os testes trocam
    por um servidor falso."""
    settings = settings or Settings()
    return [settings.exe] if Path(settings.exe).is_file() else None


def status(settings=None):
    """{state, healthy, own, pid, base_url, detail}.

    state: `ok` (no ar, subido pelo cockpit) · `externo` (no ar, mas não foi o cockpit: não
    é tocado) · `desligado` (nada no ar, porta livre) · `erro` (processo do cockpit vivo que
    não responde, ou porta ocupada por outro programa)."""
    settings = settings or Settings()
    up = healthy(settings.base_url)
    pid = own_pid()
    if up and pid:
        state = STATE_OK
        detail = f"ai-memory no ar em {settings.base_url} (subido pelo cockpit, pid {pid})"
    elif up:
        state = STATE_EXTERNAL
        detail = (f"ai-memory no ar em {settings.base_url}, subido por outro programa (não foi "
                  "o cockpit): uso, mas não paro")
    elif pid:
        state = STATE_ERROR
        detail = f"processo do cockpit vivo (pid {pid}) mas {settings.base_url} não responde"
    elif port_in_use(settings.host, settings.port):
        state = STATE_ERROR
        detail = f"a porta {settings.port} está ocupada por outro programa que não é o ai-memory"
    else:
        state = STATE_DOWN
        detail = REASON_DOWN if executable(settings) else (
            f"{REASON_DOWN}; ai-memory não instalado em {settings.exe} "
            "(rode scripts\\instalar-ai-memory.ps1)")
    return {"state": state, "healthy": up, "own": bool(pid), "pid": pid,
            "base_url": settings.base_url, "detail": detail}


# ---------------------------------------------------------------- subir e parar

def _tail(path):
    try:
        raw = Path(path).read_bytes()[-LOG_TAIL * 4:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    return " ".join(keys.mask_secrets(raw).split())[-LOG_TAIL:]


def _environment(settings, llm_key, fallback_key):
    """Ambiente do servidor: as chaves entram SÓ aqui (o arquivo vence o ambiente herdado) e
    o bind é forçado para o loopback da config."""
    env = dict(os.environ)
    env.update({"AI_MEMORY_BIND": f"{settings.host}:{settings.port}", LLM_KEY_ENV: llm_key,
                "PYTHONIOENCODING": "utf-8"})
    if fallback_key:
        env[FALLBACK_KEY_ENV] = fallback_key
    return env


def start(settings=None, *, timeout=START_TIMEOUT, on_spawn=None):
    """Sobe o ai-memory escondido e espera o `/healthz`. Devolve o `status()`.

    `on_spawn(process)`, se vier, roda logo depois do `Popen` (antes de esperar a porta): é por
    onde o servidor do cockpit põe o processo no Job Object dele.

    Já no ar (do cockpit ou de fora) = não sobe outro: devolve o estado. Levanta
    `MemoryServerError` (host fora do loopback, porta ocupada por outro programa, sem
    executável, sem chave do resumidor, não subiu a tempo)."""
    settings = settings or Settings()
    current = status(settings)
    if current["healthy"]:
        return current
    if current["own"]:
        raise MemoryServerError(f"o ai-memory do cockpit (pid {current['pid']}) está vivo mas "
                                "não responde; rode `memory stop` e tente de novo")
    if settings.host not in LOOPBACK:
        raise MemoryServerError(f"o ai-memory só sobe em 127.0.0.1 (a config pede {settings.host})")
    if port_in_use(settings.host, settings.port):
        raise MemoryServerError(f"a porta {settings.port} está ocupada por outro programa que "
                                "não é o ai-memory")
    exe = executable(settings)
    if not exe:
        raise MemoryServerError(f"ai-memory não encontrado em {settings.exe} "
                                "(rode scripts\\instalar-ai-memory.ps1)")
    llm_key = keys.read_key(LLM_KEY_ID)
    if not llm_key:
        raise MemoryServerError("sem chave do resumidor (~/.secrets/groq.key); nada foi iniciado")
    fallback_key = keys.read_key(FALLBACK_KEY_ID)
    if not fallback_key:
        log.warning("sem ~/.secrets/gemini.key: o resumo fica sem fallback Gemini")
    paths.ensure_dirs()
    out_path = paths.logs_dir() / "ai-memory.out.log"
    err_path = paths.logs_dir() / "ai-memory.err.log"
    kwargs = ({"creationflags": NO_WINDOW | NEW_GROUP} if os.name == "nt"
              else {"start_new_session": True})
    with open(out_path, "ab") as out, open(err_path, "ab") as err:
        try:
            process = subprocess.Popen(exe + SERVE_ARGS, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=err, shell=False, **kwargs,
                                       env=_environment(settings, llm_key, fallback_key))
        except OSError as exc:
            raise MemoryServerError(
                f"não consegui iniciar o ai-memory ({type(exc).__name__})") from None
    if on_spawn is not None:
        on_spawn(process)
    created = procs.start_time(process.pid)
    write_state({"pid": process.pid, "created": created, "port": settings.port,
                 "started_at": time.time()})
    log.info("ai-memory iniciado (pid %s, porta %s)", process.pid, settings.port)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if healthy(settings.base_url):
            return status(settings)
        if process.poll() is not None:
            clear_state()
            raise MemoryServerError(f"o ai-memory terminou ao subir (código {process.returncode}): "
                                    + (_tail(err_path) or _tail(out_path) or "sem saída"))
        time.sleep(0.3)
    procs.kill_tree(process.pid)
    clear_state()
    raise MemoryServerError(f"o ai-memory não respondeu em {timeout}s; encerrei o que subi")


def stop(settings=None, *, timeout=STOP_TIMEOUT):
    """Derruba a árvore do ai-memory que o cockpit subiu. Devolve (parou, mensagem).

    Servidor externo não é tocado. Nada no ar e nada registrado = já estava parado."""
    settings = settings or Settings()
    pid = own_pid()
    if pid is None:
        if healthy(settings.base_url):
            return False, (f"o ai-memory em {settings.base_url} não foi subido pelo cockpit; "
                           "não encerro (pare-o por onde foi iniciado)")
        return True, "ai-memory já estava parado"
    procs.kill_tree(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not procs.is_alive(pid) and not healthy(settings.base_url, timeout=0.5):
            clear_state()
            log.info("ai-memory encerrado (pid %s)", pid)
            return True, f"ai-memory encerrado (pid {pid} e filhos)"
        time.sleep(0.2)
    return False, (f"o ai-memory (pid {pid}) ainda responde depois de {timeout}s; "
                   "confira o gerenciador de tarefas")


def main(action, config, out=None):
    """`python -m cockpit memory start|stop|status`. Devolve o código de saída."""
    out = out or sys.stdout
    settings = Settings.from_config(config)
    try:
        if action == "start":
            current = start(settings)
            print(f"{current['state']}: {current['detail']}", file=out)
            return 0
        if action == "stop":
            stopped, message = stop(settings)
            print(message, file=out)
            return 0 if stopped else 1
        current = status(settings)
        print(f"{current['state']}: {current['detail']}", file=out)
        return 1 if current["state"] == STATE_ERROR else 0
    except MemoryServerError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
