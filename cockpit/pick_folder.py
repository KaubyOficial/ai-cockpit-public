"""Escolher a pasta do projeto pelo diálogo do Windows (Story 8.3, servidor).

O navegador não entrega caminho absoluto; o servidor roda na mesma máquina, então ele abre o
diálogo nativo (`tkinter.filedialog.askdirectory`). O diálogo roda num SUBPROCESSO curto
(`python -m cockpit.pick_folder --dialog`): o Tk quer a thread principal do processo dele, um
diálogo aberto não pode prender o servidor HTTP, e um diálogo esquecido aberto é morto pelo PID
(nunca por nome) quando passa do limite.

- `pick()`: abre o diálogo e devolve {path}. {path: None} se cancelou. Só um diálogo por vez
  (outro pedido = 409). A escolha passa pelas MESMAS travas do `files.resolve_root`: raiz do
  disco e `~\\.secrets` são recusadas, e links/junções são resolvidos antes de conferir.
- `last()`: a última pasta ESCOLHIDA (e ainda válida), guardada em `data/last-folder.json`. É o
  padrão do chat novo e o `initialdir` do próximo diálogo.

Módulo leve: não importa `ai_fallback`.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

from . import files, paths, procs

LAST_FILE = "last-folder.json"
DIALOG_TITLE = "Escolher a pasta do projeto - AI Cockpit"
DIALOG_TIMEOUT = 600        # um diálogo esquecido aberto é fechado depois de 10 min
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MSG_BUSY = "já há um diálogo de pasta aberto; termine ou feche ele primeiro"
MSG_NO_TK = ("este Python não tem o tkinter (o diálogo de pasta do Windows); "
             "digite o caminho da pasta ou reinstale o Python marcando 'tcl/tk and IDLE'")

_lock = threading.Lock()


class PickError(Exception):
    """Pedido recusado; `status` é o código HTTP."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------- travas (as do files.py)

def check_folder(path):
    """Caminho resolvido e aceito, ou PickError(400, motivo). Reusa `files.resolve_root`."""
    try:
        return str(files.resolve_root(path))
    except files.FileError as exc:
        raise PickError(400, "pasta recusada: " + exc.message.replace("'root'", "a pasta")) from None


# ---------------------------------------------------------------- última pasta escolhida

def last_path():
    return paths.data_dir() / LAST_FILE


def _read_last_raw():
    try:
        data = json.loads(last_path().read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("path") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def last():
    """Última pasta escolhida que ainda existe e passa nas travas; senão None."""
    value = _read_last_raw()
    if value is None:
        return None
    try:
        return check_folder(value)
    except PickError:
        return None


def remember(folder):
    """Grava a escolha (já validada). Falha de disco não derruba o pedido."""
    try:
        paths.ensure_dirs()
        last_path().write_bytes(json.dumps({"path": folder, "at": time.time()},
                                           ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        pass


# ---------------------------------------------------------------- o diálogo

def run_dialog(initial=None, timeout=DIALOG_TIMEOUT):
    """Abre o diálogo num subprocesso e devolve o caminho escolhido, ou None se cancelou.
    PickError 501 sem tkinter, 504 se passou do tempo (o subprocesso é morto pelo PID)."""
    argv = [sys.executable, "-m", "cockpit.pick_folder", "--dialog"]
    if initial:
        argv += ["--initial", initial]
    try:
        proc = subprocess.Popen(argv, cwd=str(paths.project_root()), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                                creationflags=NO_WINDOW)
    except OSError as exc:
        raise PickError(500, f"não consegui abrir o diálogo ({type(exc).__name__})") from None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        procs.kill_tree(proc.pid)
        proc.communicate()
        raise PickError(504, "o diálogo ficou aberto por muito tempo e foi fechado") from None
    if proc.returncode == 2:
        raise PickError(501, MSG_NO_TK)
    if proc.returncode != 0:
        raise PickError(500, "o diálogo de pasta terminou com erro")
    try:
        data = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PickError(500, "o diálogo de pasta devolveu algo ilegível") from None
    value = data.get("path") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def pick():
    """{path}: a pasta escolhida (resolvida, com as travas do files.py) ou None se cancelou.
    PickError 409 se já há um diálogo aberto; 400 se a escolha é proibida (nada é gravado)."""
    if not _lock.acquire(blocking=False):
        raise PickError(409, MSG_BUSY)
    try:
        chosen = run_dialog(last())
    finally:
        _lock.release()
    if chosen is None:
        return {"path": None}
    folder = check_folder(chosen)
    remember(folder)
    return {"path": folder}


# ---------------------------------------------------------------- subprocesso do diálogo

def _dialog_main(initial):
    """Roda no subprocesso. stdout: {"path": ...|null}. Código 2 = sem tkinter."""
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        return 2
    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        return 2
    root.withdraw()
    root.attributes("-topmost", True)    # o diálogo nasce na frente da janela do cockpit
    root.update()
    try:
        chosen = filedialog.askdirectory(parent=root, title=DIALOG_TITLE, mustexist=True,
                                         initialdir=initial or None)
    finally:
        root.destroy()
    sys.stdout.buffer.write(json.dumps({"path": chosen or None}, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m cockpit.pick_folder")
    parser.add_argument("--dialog", action="store_true", required=True)
    parser.add_argument("--initial", default=None)
    args = parser.parse_args(argv)
    return _dialog_main(args.initial)


if __name__ == "__main__":
    sys.exit(main())
