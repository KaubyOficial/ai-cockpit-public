"""Abrir e parar o cockpit sem terminal (Story 6.2): `up`, `down` e `serve --services`.

Quem manda é o Python, para dar para testar:

- `up` é idempotente. Se a porta já responde como cockpit, só abre o navegador. Senão sobe
  `serve --services` escondido e destacado, espera a porta e abre o navegador. Qualquer falha
  vira mensagem clara (e, com `--hidden`, uma janela do Windows: nada falha calado).
- `serve --services` é o servidor dono dos serviços. Antes de ouvir a porta ele sobe o FCC e o
  ai-memory que a config liga (as funções `start` de `fcc` e `memory_server`, que reusam o que já
  está no ar, inclusive um externo) e põe os que o COCKPIT subiu num Job Object
  KILL_ON_JOB_CLOSE. Resultado medido: derrubar o servidor à força (`taskkill /PID <pid> /T /F`) leva junto o FCC e o ai-memory do cockpit, pela árvore de PIDs e
  pelo job; um FCC/ai-memory que já estava no ar sem o cockpit nunca entra no job nem na árvore.
- `down` para o servidor registrado e os serviços que o cockpit subiu. Externo não é tocado.

O servidor se registra em `data/server.json` (PID + instante de criação, como `fcc.json`); um
registro de processo morto (ou PID reaproveitado) é descartado na leitura. O resultado da subida
dos serviços fica em `data/services.json` só enquanto o servidor vive.
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser

from . import dialogs, fcc, keys, memory_server, paths, procs, server
from .logsetup import get_logger

log = get_logger("launcher")

SERVER_STATE_FILE = "server.json"
SERVICES_FILE = "services.json"
SERVER_NAME = "AICockpit"
EXIT_OK, EXIT_ERROR, EXIT_SHOWN = 0, 1, 3   # EXIT_SHOWN: falhou e já mostrou a janela (--hidden)
UP_TIMEOUT = 180        # FCC (até 90 s) e ai-memory (até 120 s) sobem em paralelo ANTES da porta abrir
DOWN_TIMEOUT = 20
PROBE_TIMEOUT = 1.0
LOG_TAIL = 600
TITLE = "AI Cockpit"

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

SERVICE_LABELS = {"fcc": "FCC (modelos grátis)", "memory": "ai-memory (memória)"}


class LauncherError(RuntimeError):
    """Falha de abrir/parar, com mensagem pronta para a tela."""


# ---------------------------------------------------------------- o que a config liga

def wanted_services(config):
    """Serviços que a config liga: `fcc` se `claude_code_fcc` ou `fcc` estão enabled; `memory`
    se `memory.enabled`."""
    backends = (config or {}).get("backends") or {}
    wanted = []
    if any((backends.get(bid) or {}).get("enabled") for bid in ("claude_code_fcc", "fcc")):
        wanted.append("fcc")
    if ((config or {}).get("memory") or {}).get("enabled"):
        wanted.append("memory")
    return wanted


def _module(name):
    return fcc if name == "fcc" else memory_server


def _settings(name, config):
    return _module(name).Settings.from_config(config)


# ---------------------------------------------------------------- registro do servidor

def server_state_path():
    return paths.data_dir() / SERVER_STATE_FILE


def services_path():
    return paths.data_dir() / SERVICES_FILE


def read_server_state():
    try:
        data = json.loads(server_state_path().read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
        return None
    return data


def _unlink(path):
    try:
        path.unlink()
    except OSError:
        pass


def own_server_pid():
    """PID do servidor registrado e ainda vivo (mesmo PID, mesmo instante de criação), ou None.
    Registro velho é apagado."""
    state = read_server_state()
    if state is None:
        return None
    created = procs.start_time(state["pid"])
    if created is not None and created == state.get("created") and procs.is_alive(state["pid"]):
        return state["pid"]
    _unlink(server_state_path())
    _unlink(services_path())   # o resultado da subida de um servidor que já morreu não vale mais
    return None


def register_server(port):
    """Registra ESTE processo como o servidor. Criação exclusiva: dois servidores subindo ao
    mesmo tempo não se sobrescrevem; o 2º recebe LauncherError."""
    other = own_server_pid()
    if other is not None and other != os.getpid():
        raise LauncherError(f"já há um servidor do cockpit (pid {other}) subindo ou no ar")
    paths.ensure_dirs()
    payload = json.dumps({"pid": os.getpid(), "created": procs.start_time(os.getpid()),
                          "port": port, "started_at": time.time()}, indent=2).encode("utf-8")
    try:
        with open(server_state_path(), "xb") as handle:
            handle.write(payload)
    except FileExistsError:
        state = read_server_state()
        if state is not None and state.get("pid") == os.getpid():
            return
        _unlink(server_state_path())   # sobra de processo morto (own_server_pid já o descartou)
        with open(server_state_path(), "xb") as handle:
            handle.write(payload)


def unregister_server():
    """Apaga o registro, mas só se for deste processo (um 2º servidor que recusou subir não
    pode apagar o do 1º)."""
    state = read_server_state()
    if state is not None and state.get("pid") == os.getpid():
        _unlink(server_state_path())


# ---------------------------------------------------------------- a porta responde como cockpit?

def answers(port, timeout=PROBE_TIMEOUT):
    """`cockpit` se 127.0.0.1:port responde HTTP com `Server: AICockpit`; `outro` se algo
    escuta mas não é o cockpit; None se ninguém escuta."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=timeout).close()
    except OSError:
        return None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            response.read(1)
            name = response.getheader("Server") or ""
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return "outro"
    return "cockpit" if name.startswith(SERVER_NAME) else "outro"


# ---------------------------------------------------------------- serviços (lado do servidor)

def _start_one(name, config, job):
    """Sobe (ou reusa) um serviço. Devolve {ok, message, own}. Nunca levanta."""
    module, settings = _module(name), _settings(name, config)
    label = SERVICE_LABELS[name]
    try:
        current = module.status(settings)
        if current["healthy"]:
            if current["own"]:
                job.adopt_tree(current["pid"])   # subido pelo cockpit antes: sai junto com o servidor
                return {"ok": True, "own": True, "message": f"{label}: já no ar (do cockpit)"}
            return {"ok": True, "own": False, "message": f"{label}: já no ar por fora, não é tocado"}
        module.start(settings, on_spawn=job.adopt)
        return {"ok": True, "own": True, "message": f"{label}: no ar"}
    except (fcc.FccError, memory_server.MemoryServerError) as exc:
        return {"ok": False, "own": False, "message": f"{label}: {exc}"}
    except Exception as exc:  # noqa: BLE001 - o cockpit abre mesmo sem o serviço
        log.exception("falha inesperada ao subir %s", name)
        return {"ok": False, "own": False, "message": f"{label}: erro inesperado ({type(exc).__name__})"}


def start_services(config, job):
    """Sobe em paralelo os serviços que a config liga. {nome: {ok, message, own}}."""
    results = {}

    def work(name):
        results[name] = _start_one(name, config, job)

    threads = [threading.Thread(target=work, args=(name,), daemon=True) for name in wanted_services(config)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for name, result in sorted(results.items()):
        (log.info if result["ok"] else log.warning)("%s", result["message"])
    return results


def own_service_pids():
    """{nome: pid} dos serviços que o cockpit subiu e ainda estão vivos (só lê o registro)."""
    return {name: pid for name in ("fcc", "memory") if (pid := _module(name).own_pid())}


def stop_services(config, before=None):
    """Para o FCC e o ai-memory que o COCKPIT subiu (externo não é tocado, esteja ele ligado na
    config ou não). `before` = `own_service_pids()` de antes de matar o servidor: quem já morreu
    junto com ele é dito assim. Devolve [(nome, parou, mensagem, externo)]."""
    report = []
    for name in ("fcc", "memory"):
        module, settings = _module(name), _settings(name, config)
        label = SERVICE_LABELS[name]
        if (before or {}).get(name) and not module.own_pid():
            report.append((name, True, f"{label}: encerrado junto com o servidor (pid {before[name]})", False))
            continue
        try:
            current = module.status(settings)   # uma leitura só: cada sondagem de porta fechada custa ~1 s no Windows
            if current["state"] == "externo":
                report.append((name, True, f"{label}: de fora, mantido no ar", True))
                continue
            if not current["own"]:
                note = "já estava parado" if not current["healthy"] else "não é do cockpit"
                report.append((name, True, f"{label}: {note}", False))
                continue
            stopped, message = module.stop(settings)
        except Exception as exc:  # noqa: BLE001
            report.append((name, False, f"{label}: falhou ao parar ({type(exc).__name__})", False))
            continue
        report.append((name, stopped, f"{label}: {message}", False))
    return report


def _write_services(results):
    paths.ensure_dirs()
    services_path().write_bytes(json.dumps({"done": True, "services": results}, indent=2,
                                           ensure_ascii=False).encode("utf-8"))


def read_services():
    try:
        data = json.loads(services_path().read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run_server(port, config, *, with_services, announce=print):
    """`serve` com registro em `data/server.json` e, com `with_services`, o FCC e o ai-memory
    da config sob o Job Object deste processo. Porta ocupada = `server.PortBusy`, sem subir
    nada. Ao sair (Ctrl+C ou fim normal) para o que o cockpit subiu e desfaz o registro."""
    if answers(port) is not None:
        raise server.PortBusy(f"porta {port} ocupada; feche o outro cockpit")
    try:
        register_server(port)
    except LauncherError as exc:
        raise server.PortBusy(str(exc)) from None
    job = procs.ServiceJob()
    try:
        _unlink(services_path())
        if with_services:
            _write_services(start_services(config, job))
        server.serve(port, announce=announce)
    finally:
        if with_services:
            stop_services(config)
        job.close()
        _unlink(services_path())
        unregister_server()


# ---------------------------------------------------------------- up

def _tail(path):
    try:
        raw = path.read_bytes()[-LOG_TAIL * 4:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    return " ".join(keys.mask_secrets(raw).split())[-LOG_TAIL:]


def server_argv(port):
    """Comando que sobe o servidor dono dos serviços (os testes trocam por um com fakes)."""
    return [sys.executable, "-m", "cockpit", "serve", "--port", str(port), "--services"]


def spawn_server(port):
    """Sobe `serve --services` escondido e destacado do chamador. Devolve o Popen."""
    paths.ensure_dirs()
    out_path, err_path = paths.logs_dir() / "server.out.log", paths.logs_dir() / "server.err.log"
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    kwargs = ({"creationflags": NO_WINDOW | NEW_GROUP} if os.name == "nt"
              else {"start_new_session": True})
    argv = server_argv(port)
    with open(out_path, "ab") as out, open(err_path, "ab") as err:
        try:
            return subprocess.Popen(argv, cwd=str(paths.project_root()), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, env=env, shell=False, **kwargs)
        except OSError as exc:
            raise LauncherError(f"não consegui iniciar o servidor ({type(exc).__name__})") from None


def _wait_for_server(port, process, pid, timeout):
    """Espera a porta responder como cockpit. `process`: o Popen que ESTE `up` criou; `pid`: o
    servidor de outro `up` que já está subindo (quando não há Popen)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = answers(port)
        if found == "cockpit":
            return
        if found == "outro":
            raise LauncherError(f"a porta {port} está ocupada por outro programa que não é o cockpit")
        if process is not None and process.poll() is not None:
            detail = _tail(paths.logs_dir() / "server.err.log") or _tail(paths.logs_dir() / "server.out.log")
            raise LauncherError(f"o servidor terminou ao subir (código {process.returncode}): "
                                + (detail or "sem saída; veja data\\logs\\cockpit.log"))
        if process is None and not procs.is_alive(pid):
            raise LauncherError("o servidor que estava subindo terminou antes de abrir a porta; "
                                "veja data\\logs\\server.err.log")
        time.sleep(0.4)
    if process is not None:
        procs.kill_tree(process.pid)
    raise LauncherError(f"o servidor não respondeu na porta {port} em {timeout}s; encerrei o que subi")


def up(config, port, *, open_browser=True, hidden=False, timeout=UP_TIMEOUT, out=None,
       opener=None):
    """Abre o cockpit. Devolve o código de saída (0 ok; 1 falhou; 3 falhou e mostrou a janela)."""
    out = out or sys.stdout
    opener = opener or webbrowser.open
    url = f"http://127.0.0.1:{port}"
    warnings = []
    try:
        found = answers(port)
        if found == "outro":
            raise LauncherError(f"a porta {port} está ocupada por outro programa que não é o cockpit")
        if found == "cockpit":
            print(f"AI Cockpit já está no ar em {url}", file=out)
        else:
            pid = own_server_pid()
            process = None
            if pid is None:
                process = spawn_server(port)
                print(f"servidor iniciado (pid {process.pid})", file=out, flush=True)
            else:
                print(f"servidor já está subindo (pid {pid})", file=out, flush=True)
            _wait_for_server(port, process, pid, timeout)
            print(f"AI Cockpit no ar em {url}", file=out)
            state = read_services() or {}
            for name, result in sorted((state.get("services") or {}).items()):
                print(result["message"], file=out)
                if not result["ok"]:
                    warnings.append(result["message"])
    except LauncherError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        if hidden:
            dialogs.message_box(TITLE, f"O AI Cockpit não abriu.\n\n{exc}\n\nLog: {paths.logs_dir()}")
            return EXIT_SHOWN
        return EXIT_ERROR
    if open_browser:
        opener(url)
    if warnings:
        note = ("O AI Cockpit abriu, mas faltou:\n\n" + "\n".join(warnings)
                + "\n\nOs chats que não dependem disso funcionam normalmente.")
        print("aviso: " + " | ".join(warnings), file=sys.stderr)
        if hidden:
            dialogs.message_box(TITLE, note, "warning")
    return EXIT_OK


# ---------------------------------------------------------------- down

def down(config, port, *, hidden=False, timeout=DOWN_TIMEOUT, out=None):
    """Para o servidor registrado e o que o cockpit subiu (FCC, ai-memory). 0 ok, 1 falhou."""
    out = out or sys.stdout
    lines, ok = [], True
    pid = own_server_pid()
    before = own_service_pids()
    if pid is not None:
        procs.kill_tree(pid)
        deadline = time.monotonic() + timeout
        still_up = True
        while still_up and time.monotonic() < deadline:
            still_up = procs.is_alive(pid) or answers(port) == "cockpit"
            if still_up:
                time.sleep(0.2)
        if still_up:
            ok = False
            lines.append(f"o servidor (pid {pid}) ainda responde depois de {timeout}s; "
                         "confira o gerenciador de tarefas")
        else:
            _unlink(server_state_path())
            lines.append(f"servidor encerrado (pid {pid} e filhos)")
    elif answers(port) == "cockpit":
        ok = False
        lines.append(f"o servidor na porta {port} não foi subido por este programa (sem registro); "
                     "não encerro. Feche-o por onde foi iniciado")
    else:
        lines.append("servidor já estava parado")
    for _name, stopped, message, _external in stop_services(config, before):
        ok = ok and stopped
        lines.append(message)
    for line in lines:
        print(line, file=out)
        (log.info if ok else log.warning)("down: %s", line)
    if hidden:
        dialogs.message_box(TITLE, "\n".join(lines), "info" if ok else "error")
    if ok:
        return EXIT_OK
    return EXIT_SHOWN if hidden else EXIT_ERROR
