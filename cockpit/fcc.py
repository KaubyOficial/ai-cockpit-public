"""free-claude-code (FCC) como proxy local do AI Cockpit (Story 2.3).

O FCC é um servidor separado (AGPL-3.0: só como processo à parte) que fala o formato da
Anthropic (`/v1/messages`) e o da OpenAI (`/v1/chat/completions`) e encaminha para um
provedor grátis. Fatos MEDIDOS em um spike que este
módulo segue:

- `fcc-server` sobe em `0.0.0.0` e sem autenticação por padrão: o cockpit sempre o sobe com
  `HOST=127.0.0.1`. `--help` SOBE o servidor (só `--version` é seguro): nunca se chama com
  argumento desconhecido.
- A escolha do provedor/modelo vai por variáveis de ambiente do processo (`MODEL`,
  `<PROVEDOR>_API_KEY`); nada é gravado em `~\\.fcc\\.env` e nada global muda. A chave só vive
  no ambiente do processo do servidor (lida de `~\\.secrets`; nunca em log nem em tela).
- `FCC_OPEN_BROWSER=false` impede que ele abra o Admin no navegador na subida.
- O PID que o `Popen` devolve é o do launcher; quem escuta a porta é um filho Python.
  Parar = matar a ÁRVORE daquele PID, nunca por nome de imagem.
- Provedor que de fato carrega o Claude Code: NVIDIA NIM `nemotron-3-ultra-550b-a55b`
  (Groq grátis estoura o limite por minuto; Gemini novo dá 402).

Quem sobe o servidor é registrado em `data/fcc.json` (PID + instante de criação do
processo). `stop` só derruba o FCC que o cockpit subiu: um FCC que já estava no ar (do dono,
ou de outro programa) é reportado como "externo" e não é tocado.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import keys, paths, procs
from .logsetup import get_logger

log = get_logger("fcc")

DEFAULT_BASE_URL = "http://127.0.0.1:8082"
DEFAULT_MODEL = "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_KEY_FILE = "~/.secrets/nvidia.key"
DEFAULT_KEY_ID = "nvidia"
DEFAULT_KEY_ENV = "NVIDIA_NIM_API_KEY"
CLAUDE_BACKEND = "claude_code_fcc"   # a config de subida mora neste backend
HEALTH_TIMEOUT = 1.0                 # `available()` não pode travar a tela
START_TIMEOUT = 90
STOP_TIMEOUT = 15
LOCAL_TOKEN = "fcc-local"            # o FCC sem PROXY_AUTH aceita qualquer valor
STATE_FILE = "fcc.json"
LOG_TAIL = 600

REASON_DOWN = "FCC desligado"

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


class FccError(RuntimeError):
    """Falha de subida/parada, com mensagem pronta para a tela."""


# ---------------------------------------------------------------- configuração

class Settings:
    """Como subir o FCC. Vem do backend `claude_code_fcc` da config (padrões acima)."""

    def __init__(self, cfg=None):
        cfg = dict(cfg or {})
        self.base_url = (cfg.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        parsed = urlparse(self.base_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 8082
        self.model = cfg.get("model") or DEFAULT_MODEL
        self.key_file = cfg.get("fcc_key_file") or DEFAULT_KEY_FILE
        self.key_id = cfg.get("fcc_key_id") or DEFAULT_KEY_ID
        self.key_env = cfg.get("fcc_key_env") or DEFAULT_KEY_ENV

    @classmethod
    def from_config(cls, config):
        return cls(((config or {}).get("backends") or {}).get(CLAUDE_BACKEND))


# ---------------------------------------------------------------- saúde

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 nunca por proxy


def healthy(base_url=DEFAULT_BASE_URL, timeout=HEALTH_TIMEOUT):
    """True se `GET <base_url>/health` responde `{"status": "healthy"}`. Nunca levanta."""
    base = (base_url or DEFAULT_BASE_URL).rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    try:
        with _opener.open(urllib.request.Request(base + "/health"), timeout=timeout) as response:
            return response.status == 200 and json.load(response).get("status") == "healthy"
    except Exception:  # noqa: BLE001 - qualquer falha = não está no ar
        return False


def port_in_use(host, port):
    """True se algo aceita conexão em host:port."""
    try:
        with socket.create_connection((host, port), timeout=HEALTH_TIMEOUT):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- registro do que o cockpit subiu

def state_path():
    return paths.data_dir() / STATE_FILE


def read_state():
    """{pid, created, port, model, started_at} do FCC que o cockpit subiu, ou None."""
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
    """PID do FCC subido pelo cockpit e ainda vivo (mesmo PID, mesmo instante de criação),
    ou None. Registro velho (processo morto ou PID reaproveitado) é apagado."""
    state = read_state()
    if state is None:
        return None
    created = procs.start_time(state["pid"])
    if created is not None and created == state.get("created"):
        return state["pid"]
    clear_state()
    return None


def status(settings=None):
    """{state, healthy, own, pid, base_url, model, message}.

    state: `parado` · `rodando` (subido pelo cockpit) · `externo` (no ar, mas não foi o
    cockpit: não é tocado) · `sem resposta` (processo do cockpit vivo, servidor não
    responde: ainda subindo ou travado)."""
    settings = settings or Settings()
    up = healthy(settings.base_url)
    pid = own_pid()
    if up and pid:
        state, message = "rodando", f"FCC no ar em {settings.base_url} (subido pelo cockpit, pid {pid})"
    elif up:
        state = "externo"
        message = (f"FCC no ar em {settings.base_url}, subido por outro programa (não foi o "
                   "cockpit): uso, mas não paro")
    elif pid:
        state = "sem resposta"
        message = f"processo do cockpit vivo (pid {pid}) mas {settings.base_url} não responde"
    else:
        state, message = "parado", REASON_DOWN
    state_model = (read_state() or {}).get("model") if pid else None
    return {"state": state, "healthy": up, "own": bool(pid), "pid": pid,
            "base_url": settings.base_url, "model": state_model or (settings.model if pid else None),
            "message": message}


# ---------------------------------------------------------------- subir e parar

def executable():
    """argv que inicia o `fcc-server` (PATH, senão `~/.local/bin`), ou None. Os testes
    trocam por um servidor falso."""
    found = shutil.which("fcc-server")
    if found:
        return [found]
    candidate = Path.home() / ".local" / "bin" / ("fcc-server.exe" if os.name == "nt" else "fcc-server")
    return [str(candidate)] if candidate.is_file() else None


def _tail(path):
    try:
        raw = Path(path).read_bytes()[-LOG_TAIL * 4:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    return " ".join(keys.mask_secrets(raw).split())[-LOG_TAIL:]


def _environment(settings, secret):
    env = dict(os.environ)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(name, None)  # o servidor não herda o roteamento de quem o chamou
    env.update({"HOST": settings.host, "PORT": str(settings.port), "MODEL": settings.model,
                "PYTHONIOENCODING": "utf-8", "FCC_OPEN_BROWSER": "false",
                settings.key_env: secret})
    return env


def start(settings=None, *, timeout=START_TIMEOUT, on_spawn=None):
    """Sobe o `fcc-server` escondido e espera ele responder. Devolve o `status()`.

    `on_spawn(process)`, se vier, roda logo depois do `Popen` (antes de esperar a porta): é por
    onde o servidor do cockpit põe o processo no Job Object dele.

    Já no ar (do cockpit ou de fora) = não sobe outro: devolve o estado. Levanta `FccError`
    (porta ocupada por outro programa, sem executável, sem chave, não subiu a tempo)."""
    settings = settings or Settings()
    current = status(settings)
    if current["healthy"]:
        return current
    if current["own"]:
        raise FccError(f"o FCC do cockpit (pid {current['pid']}) está vivo mas não responde; "
                       "rode `fcc stop` e tente de novo")
    if port_in_use(settings.host, settings.port):
        raise FccError(f"a porta {settings.port} está ocupada por outro programa que não é o FCC")
    exe = executable()
    if not exe:
        raise FccError("fcc-server não encontrado (nem no PATH, nem em ~/.local/bin)")
    secret = keys.read_key(settings.key_id, settings.key_file)
    if not secret:
        raise FccError(f"sem chave do provedor grátis ({settings.key_file}); nada foi iniciado")
    paths.ensure_dirs()
    out_path, err_path = paths.logs_dir() / "fcc.out.log", paths.logs_dir() / "fcc.err.log"
    kwargs = ({"creationflags": NO_WINDOW | NEW_GROUP} if os.name == "nt"
              else {"start_new_session": True})
    with open(out_path, "ab") as out, open(err_path, "ab") as err:
        try:
            process = subprocess.Popen(exe, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       env=_environment(settings, secret), shell=False, **kwargs)
        except OSError as exc:
            raise FccError(f"não consegui iniciar o fcc-server ({type(exc).__name__})") from None
    if on_spawn is not None:
        on_spawn(process)
    created = procs.start_time(process.pid)
    write_state({"pid": process.pid, "created": created, "port": settings.port,
                 "model": settings.model, "started_at": time.time()})
    log.info("fcc-server iniciado (pid %s, porta %s, modelo %s)", process.pid, settings.port,
             settings.model)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if healthy(settings.base_url):
            return status(settings)
        if process.poll() is not None:
            clear_state()
            raise FccError(f"o fcc-server terminou ao subir (código {process.returncode}): "
                           + (_tail(err_path) or _tail(out_path) or "sem saída"))
        time.sleep(0.4)
    procs.kill_tree(process.pid)
    clear_state()
    raise FccError(f"o fcc-server não respondeu em {timeout}s; encerrei o que subi")


def stop(settings=None, *, timeout=STOP_TIMEOUT):
    """Derruba a árvore do FCC que o cockpit subiu. Devolve (parou, mensagem).

    FCC externo não é tocado. Nada no ar e nada registrado = já estava parado."""
    settings = settings or Settings()
    pid = own_pid()
    if pid is None:
        if healthy(settings.base_url):
            return False, (f"o FCC em {settings.base_url} não foi subido pelo cockpit; "
                           "não encerro (pare-o por onde foi iniciado)")
        return True, "FCC já estava parado"
    procs.kill_tree(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not procs.is_alive(pid) and not healthy(settings.base_url, timeout=0.5):
            clear_state()
            log.info("fcc-server encerrado (pid %s)", pid)
            return True, f"FCC encerrado (pid {pid} e filhos)"
        time.sleep(0.2)
    return False, f"o FCC (pid {pid}) ainda responde depois de {timeout}s; confira o gerenciador de tarefas"


def main(action, config, out=None):
    """`python -m cockpit fcc start|stop|status`. Devolve o código de saída."""
    out = out or sys.stdout
    settings = Settings.from_config(config)
    try:
        if action == "start":
            current = start(settings)
            print(current["message"], file=out)
            return 0
        if action == "stop":
            stopped, message = stop(settings)
            print(message, file=out)
            return 0 if stopped else 1
        current = status(settings)
        print(f"{current['state']}: {current['message']}", file=out)
        if current["model"]:
            print(f"modelo: {current['model']}", file=out)
        return 0
    except FccError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
