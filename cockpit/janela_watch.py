"""Fechar a janela do cockpit PARA o cockpit (Story 8.5, decisão dele 11/11).

Mecanismo: um VIGIA, processo próprio e escondido (`python -m cockpit watch-window`), que o `open`
deixa de pé quando a janela está na tela. Ele guarda o HWND da janela do NOSSO perfil e, a cada
segundo, pergunta ao Windows se esse HWND ainda existe (`IsWindow` + visível + classe do Edge;
minimizada continua visível, então minimizar não conta como fechar). Sumiu: dá uma carência
(`GRACE`) procurando a janela de novo; se ela volta (recarga que recriou a janela, ou `abrir.cmd`
logo depois de fechar) o vigia a adota e reaplica o ícone; se não volta, chama `launcher.down`, o
MESMO caminho do `parar.cmd`: derruba a árvore do servidor e só o FCC/ai-memory que o cockpit
subiu (externo nunca é tocado). O resultado vai para `data\\logs\\cockpit.log`, o log do servidor.

Por que o vigia e não um batimento da página:
- recarregar/navegar/minimizar a página não mexe no HWND (a aba em segundo plano pode até pausar
  timers; um batimento por JS teria de adivinhar a diferença entre "fechou" e "congelou");
- a decisão não depende do servidor estar saudável (um servidor ocupado com um chat não pode
  "esquecer" de parar) nem do navegador usado: só vale quem abriu pelo `open` no modo janela,
  porque só o `open` sobe o vigia. Aba comum, navegador padrão (sem Edge) e `serve` puro
  nunca têm vigia, portanto nunca param sozinhos;
- não depende do Edge de uso diário: o HWND achado é o do processo do perfil `data\\janela`.

Sem órfãos: o vigia só vive enquanto o servidor que ele vigia (PID + instante de criação, o mesmo
`own_server_pid` do launcher) vive. Servidor parado pelo `parar.cmd`, por crash ou trocado por
outro = o vigia sai sozinho em ~1 s. Só existe um vigia por servidor (`data\\janela-watch.json`,
criação exclusiva). O `open` marca "abrindo" (`data\\janela-abrindo.json`) antes de decidir o que
fazer e limpa a marca ao terminar, para o vigia não parar o servidor debaixo de um `abrir.cmd` que
acabou de fechar e reabrir.
"""
import json
import os
import subprocess
import sys
import time

from . import janela, launcher, paths, procs
from .logsetup import get_logger

log = get_logger("janela_watch")

WATCH_FILE = "janela-watch.json"
OPENING_FILE = "janela-abrindo.json"
POLL = 1.0               # intervalo do vigia
GRACE = 8.0              # janela sumida há tanto tempo, e ninguém reabrindo = para
FIRST_WINDOW_WAIT = 30.0  # espera a janela aparecer; sem ela o vigia sai SEM parar nada
OPENING_TTL = 45.0       # rede de segurança: se o `open` morrer sem limpar a marca, ela vale só isso
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


# ---------------------------------------------------------------- arquivos de estado

def watch_path():
    return paths.data_dir() / WATCH_FILE


def opening_path():
    return paths.data_dir() / OPENING_FILE


def _read_json(path):
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _unlink(path):
    try:
        path.unlink()
    except OSError:
        pass


def mark_opening(now=None):
    """Um `open` começou: o vigia não para o servidor enquanto este instante for recente."""
    paths.ensure_dirs()
    stamp = time.time() if now is None else now
    opening_path().write_bytes(json.dumps({"at": stamp}).encode("utf-8"))


def clear_opening():
    """O `open` terminou (janela na tela, ou falhou): já não há o que esperar."""
    _unlink(opening_path())


def opening_in_progress(now=None):
    data = _read_json(opening_path())
    if not data or not isinstance(data.get("at"), (int, float)):
        return False
    return ((time.time() if now is None else now) - data["at"]) < OPENING_TTL


def own_watcher():
    """Registro do vigia vivo (mesmo PID e instante de criação), ou None. Registro velho é apagado."""
    state = _read_json(watch_path())
    if state is None or not isinstance(state.get("pid"), int):
        return None
    created = procs.start_time(state["pid"])
    if created is not None and created == state.get("created") and procs.is_alive(state["pid"]):
        return state
    _unlink(watch_path())
    return None


def register_watcher(server_pid, wait=6.0, poll=0.3):
    """Registra ESTE processo como o vigia do servidor `server_pid` (criação exclusiva). False se já
    há outro vigia vivo para o mesmo servidor. Um vigia de OUTRO servidor (já morto) some em ~1 s:
    espera um pouco por ele em vez de pisar no registro."""
    deadline = time.monotonic() + wait
    payload = json.dumps({"pid": os.getpid(), "created": procs.start_time(os.getpid()),
                          "server_pid": server_pid}).encode("utf-8")
    while True:
        other = own_watcher()
        if other is not None and other["pid"] == os.getpid():
            return True
        if other is not None and other.get("server_pid") == server_pid:
            return False
        if other is None:
            paths.ensure_dirs()
            try:
                with open(watch_path(), "xb") as handle:
                    handle.write(payload)
                return True
            except FileExistsError:
                pass   # perdeu a corrida para outro vigia; reavalia
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def unregister_watcher():
    state = _read_json(watch_path())
    if state is not None and state.get("pid") == os.getpid():
        _unlink(watch_path())


# ---------------------------------------------------------------- subir o vigia (lado do `open`)

def watcher_argv(port, server_pid):
    return [sys.executable, "-m", "cockpit", "watch-window", "--port", str(port),
            "--server-pid", str(server_pid)]


def _spawn(argv):
    paths.ensure_dirs()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    kwargs = ({"creationflags": NO_WINDOW | NEW_GROUP} if os.name == "nt" else {"start_new_session": True})
    return subprocess.Popen(argv, cwd=str(paths.project_root()), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, shell=False,
                            close_fds=True, **kwargs)


def ensure(port, *, spawner=None, server_pid=None, current_watcher=None):
    """Garante um vigia para o servidor que o cockpit subiu. Devolve "iniciado" | "ja-vigiando" |
    "sem-registro". Sem registro (servidor de `serve` puro, subido por fora) não há o que parar
    daqui: nenhum vigia, o servidor nunca para sozinho."""
    pid = launcher.own_server_pid() if server_pid is None else server_pid
    if pid is None:
        return "sem-registro"
    watcher = own_watcher() if current_watcher is None else current_watcher()
    if watcher is not None and watcher.get("server_pid") == pid:
        return "ja-vigiando"
    (spawner or _spawn)(watcher_argv(port, pid))
    return "iniciado"


# ---------------------------------------------------------------- o vigia

def watch(*, find, exists, server_alive, stop, apply_icon, opening, clock=time.monotonic,
          sleep=time.sleep, poll=POLL, grace=GRACE, first_wait=FIRST_WINDOW_WAIT):
    """Laço do vigia (tudo injetável para os testes). Devolve por que saiu:
    "parou" (janela fechada e passou a carência: `stop()` chamado) | "servidor-saiu" | "sem-janela"."""
    hwnd = None
    started = clock()
    while hwnd is None:
        if not server_alive():
            return "servidor-saiu"
        hwnd = find()
        if hwnd is None:
            if clock() - started >= first_wait:
                log.info("vigia: a janela não apareceu em %.0fs; saio sem parar nada", first_wait)
                return "sem-janela"
            sleep(poll)
    log.info("vigia: janela do cockpit achada (hwnd %s)", hwnd)
    apply_icon(hwnd)
    while True:
        sleep(poll)
        if not server_alive():
            log.info("vigia: o servidor que eu vigiava já não está no ar; saio")
            return "servidor-saiu"
        if exists(hwnd):
            apply_icon(hwnd)    # idempotente; refaz se o Edge trocou o ícone pelo favicon
            continue
        log.info("vigia: janela do cockpit fechada; carência de %.0fs antes de parar", grace)
        gone_at = clock()
        back = None
        while back is None:
            if not server_alive():
                return "servidor-saiu"
            back = find()
            if back is not None:
                break
            if clock() - gone_at >= grace and not opening():
                break
            sleep(poll)
        if back is not None:
            hwnd = back
            log.info("vigia: a janela voltou (hwnd %s) dentro da carência; não paro nada", hwnd)
            apply_icon(hwnd)
            continue
        log.info("vigia: janela fechada e ninguém reabrindo; parando o cockpit (mesmo caminho do parar.cmd)")
        stop()
        return "parou"


def run(port, server_pid, config):
    """Ponto de entrada de `python -m cockpit watch-window`. Devolve o código de saída."""
    if not register_watcher(server_pid):
        log.info("vigia: já existe um vigia para o servidor %s; saio", server_pid)
        return 0
    folder = janela.profile_dir()

    def stop():
        class _Sink:
            def write(self, _text):
                return 0

            def flush(self):
                return None

        code = launcher.down(config, port, hidden=False, out=_Sink())
        (log.info if code == launcher.EXIT_OK else log.warning)(
            "vigia: down terminou com código %s (ver as linhas 'down:' acima)", code)

    try:
        reason = watch(
            find=lambda: janela.find_window(folder),
            exists=janela.window_exists,
            server_alive=lambda: launcher.own_server_pid() == server_pid,
            stop=stop,
            apply_icon=janela.apply_icon,
            opening=opening_in_progress,
        )
        log.info("vigia: encerrado (%s)", reason)
    finally:
        unregister_watcher()
    return 0
