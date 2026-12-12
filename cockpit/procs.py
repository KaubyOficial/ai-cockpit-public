"""Subprocessos de CLI com morte da ÁRVORE inteira (NFR8, Story 2.1).

Os backends de CLI (Claude Code, depois Codex) sobem um agente que por sua vez sobe
outros processos (node, bash, python...). Matar só o PID filho deixa esses netos
órfãos, então cada subprocesso nasce preso a uma estrutura que mata a árvore:

- Windows: um Job Object por subprocesso com KILL_ON_JOB_CLOSE. Fechar/terminar o job
  mata filho, netos e bisnetos, e também quando o próprio Python morre (o Windows
  fecha o handle). Antes do job, `taskkill /PID <pid> /T /F` (só a árvore daquele PID,
  nunca por nome de imagem: a sessão do dono também é um claude.exe).
- POSIX: o filho vira líder de sessão e `killpg` derruba o grupo.

`CliRun` roda um comando com o prompt no stdin e entrega o stdout linha a linha com
prazo total. Todo `CliRun` vivo fica num registro (por `tag`, normalmente o id do
chat) para o servidor derrubar tudo no desligamento (`kill_all`) ou um chat só
(`kill_tag`). Nada de texto da conversa vai ao log.
"""
import atexit
import ctypes
import os
import queue
import subprocess
import sys
import threading
import time

from .logsetup import get_logger

log = get_logger("procs")

IS_WINDOWS = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STDERR_MAX = 20000
KILL_GRACE_SECONDS = 10
_EOF = object()

_registry_lock = threading.Lock()
_registry: dict = {}  # tag -> set[CliRun]


# ---------------------------------------------------------------- Windows: Job Object

if IS_WINDOWS:
    from ctypes import wintypes

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                             ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetExitCodeProcess.restype = wintypes.BOOL
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetProcessTimes.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4

    _TH32CS_SNAPPROCESS = 0x2
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.Process32FirstW.restype = wintypes.BOOL
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    _k32.Process32NextW.restype = wintypes.BOOL
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]


def _job_for(process):
    """Job Object (KILL_ON_JOB_CLOSE) com `process` dentro, ou None se o Windows recusar
    (o chamador cai no taskkill)."""
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = _k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                      ctypes.byref(info), ctypes.sizeof(info))
    if ok:
        ok = _k32.AssignProcessToJobObject(job, int(process._handle))
    if not ok:
        _k32.CloseHandle(job)
        return None
    return job


def is_alive(pid):
    """True se o PID existe e não terminou. Nunca manda sinal ao processo."""
    if IS_WINDOWS:
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _k32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_time(pid):
    """Instante de criação do processo (inteiro opaco; só serve para comparar), ou None se
    o PID não existe. Junto com o PID identifica o processo: o Windows reaproveita PIDs, e
    matar a árvore de um PID que mudou de dono derrubaria o processo errado."""
    if IS_WINDOWS:
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            created, _exit, _kernel, _user = (wintypes.FILETIME() for _ in range(4))
            if not _k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(_exit),
                                        ctypes.byref(_kernel), ctypes.byref(_user)):
                return None
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            _k32.CloseHandle(handle)
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as handle:
            return int(handle.read().rsplit(b")", 1)[1].split()[19])  # starttime, em ticks
    except (OSError, ValueError, IndexError):
        return None


def descendants(pid):
    """PIDs de todos os descendentes de `pid` (filhos, netos...) que existem agora. Só Windows
    (snapshot do Toolhelp32); no POSIX devolve [] (o grupo de processos já cobre a árvore)."""
    if not IS_WINDOWS:
        return []
    snapshot = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        return []
    children = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(_ProcessEntry)
        ok = _k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            ok = _k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _k32.CloseHandle(snapshot)
    found, queue_ = [], [int(pid)]
    while queue_:
        for child in children.get(queue_.pop(), ()):
            if child not in found and child != int(pid):
                found.append(child)
                queue_.append(child)
    return found


def kill_tree(pid):
    """Mata a árvore do PID (`taskkill /PID <pid> /T /F` no Windows; grupo no POSIX). Só
    aquele PID e os descendentes dele, nunca por nome de imagem."""
    if IS_WINDOWS:
        try:
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True,
                           timeout=KILL_GRACE_SECONDS, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("taskkill do pid %s falhou: %s", pid, type(exc).__name__)
        return
    import signal
    try:
        os.killpg(int(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


# ---------------------------------------------------------------- serviços do servidor

class ServiceJob:
    """Job Object (KILL_ON_JOB_CLOSE) que o servidor mantém para os serviços que ele sobe
    (FCC, ai-memory). Quem entra no job morre junto com o servidor, mesmo quando o servidor é
    derrubado à força (`taskkill /T /F` do "Parar tudo", fim de sessão, crash): o Windows fecha
    o handle do job e mata os membros, inclusive netos que a árvore de PIDs já não alcança.
    Um serviço de FORA (que o cockpit não subiu) nunca entra aqui.

    Fora do Windows não há job: `adopt*` não faz nada e devolve False (o chamador cai na árvore
    de processos, que `kill_tree` já cobre)."""

    _SET_QUOTA = 0x0100
    _TERMINATE = 0x0001

    def __init__(self):
        self._job = None
        self._lock = threading.Lock()
        if IS_WINDOWS:
            job = _k32.CreateJobObjectW(None, None)
            if job:
                info = _ExtendedLimit()
                info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if _k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                                ctypes.byref(info), ctypes.sizeof(info)):
                    self._job = job
                else:
                    _k32.CloseHandle(job)
            if self._job is None:
                log.warning("sem Job Object para os serviços; a morte deles usa só a árvore de PIDs")

    @property
    def active(self):
        return self._job is not None

    def adopt_pid(self, pid):
        """Põe o processo `pid` no job. True se entrou (ou se já estava no job)."""
        with self._lock:
            if self._job is None:
                return False
            handle = _k32.OpenProcess(self._SET_QUOTA | self._TERMINATE, False, int(pid))
            if not handle:
                log.warning("não consegui abrir o pid %s para o job", pid)
                return False
            try:
                ok = bool(_k32.AssignProcessToJobObject(self._job, handle))
            finally:
                _k32.CloseHandle(handle)
            if not ok:
                log.warning("o Windows recusou o pid %s no job (erro %s)", pid, ctypes.get_last_error())
            return ok

    def adopt_tree(self, pid):
        """`adopt_pid` no processo e em todos os descendentes que ele já tem (um serviço subido
        ANTES por `fcc start` já tem filhos que o job, sozinho, não alcançaria). True se o
        processo raiz entrou."""
        entered = self.adopt_pid(pid)
        if entered:
            for child in descendants(pid):
                self.adopt_pid(child)
        return entered

    def adopt(self, process):
        """Como `adopt_pid`, para um `subprocess.Popen` recém-criado."""
        return self.adopt_pid(process.pid)

    def close(self):
        """Fecha o job: mata tudo que está dentro. Idempotente."""
        with self._lock:
            job, self._job = self._job, None
        if job is not None:
            _k32.TerminateJobObject(job, 1)
            _k32.CloseHandle(job)


# ---------------------------------------------------------------- execução

class CliRun:
    """Um comando de CLI: prompt no stdin, stdout em linhas, árvore morta no fim.

    Uso: `with CliRun(cmd, input_text=..., cwd=..., env=..., timeout=..., tag=...) as run:`
    e `for line in run.lines()`. Sair do `with` (inclusive por exceção ou por
    `GeneratorExit` do gerador do backend) mata a árvore. `returncode` e `stderr`
    valem depois que `lines()` terminou.
    """

    def __init__(self, cmd, *, input_text, cwd, env, timeout, tag=None):
        self.cmd = list(cmd)
        self.timeout = timeout
        self.tag = tag
        self.returncode = None
        self._deadline = time.monotonic() + timeout
        self._killed = False
        self._kill_lock = threading.Lock()
        self._job = None
        self._stderr = []
        self._queue = queue.Queue()
        kwargs = {"creationflags": NO_WINDOW} if IS_WINDOWS else {"start_new_session": True}
        # FileNotFoundError/OSError sobem para o backend decidir (Unavailable).
        self.process = subprocess.Popen(
            self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(cwd), env=env, shell=False, **kwargs)
        self.pid = self.process.pid
        if IS_WINDOWS:
            self._job = _job_for(self.process)
            if self._job is None:
                log.warning("sem Job Object para o pid %s; a morte da árvore usa taskkill", self.pid)
        with _registry_lock:
            _registry.setdefault(tag, set()).add(self)
        self._threads = [
            threading.Thread(target=self._feed, args=(input_text,), daemon=True),
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    # ---- threads

    def _feed(self, text):
        try:
            self.process.stdin.write(text.encode("utf-8"))
            self.process.stdin.close()
        except (OSError, ValueError):  # filho já saiu/foi morto: quem lê descobre pelo stdout
            pass

    def _read_stdout(self):
        try:
            for raw in self.process.stdout:
                self._queue.put(raw.decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(_EOF)

    def _read_stderr(self):
        size = 0
        try:
            for raw in self.process.stderr:
                if size < STDERR_MAX:
                    chunk = raw.decode("utf-8", errors="replace")
                    self._stderr.append(chunk)
                    size += len(chunk)
        except (OSError, ValueError):
            pass

    # ---- API

    @property
    def stderr(self):
        return "".join(self._stderr)

    def lines(self):
        """Linhas do stdout até o EOF. Passou do prazo = mata a árvore e levanta
        TimeoutError. No fim, `returncode` fica preenchido."""
        while True:
            remaining = self._deadline - time.monotonic()
            try:
                item = self._queue.get(timeout=max(remaining, 0.01))
            except queue.Empty:
                self.kill()
                raise TimeoutError(f"CLI passou de {self.timeout}s") from None
            if item is _EOF:
                break
            yield item
        try:
            self.returncode = self.process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            self.kill()
            self.returncode = self.process.wait()
        for thread in self._threads[2:]:  # stderr: dá tempo de entregar o final
            thread.join(timeout=2)

    def kill(self):
        """Mata a árvore (idempotente, qualquer thread). Nunca por nome de imagem."""
        with self._kill_lock:
            if self._killed:
                return
            self._killed = True
        if self.process.poll() is None:
            if IS_WINDOWS:
                try:
                    subprocess.run(["taskkill", "/PID", str(self.pid), "/T", "/F"],
                                   capture_output=True, timeout=KILL_GRACE_SECONDS,
                                   creationflags=NO_WINDOW)
                except (OSError, subprocess.SubprocessError) as exc:
                    log.warning("taskkill do pid %s falhou: %s", self.pid, type(exc).__name__)
            else:
                self._killpg()
        elif not IS_WINDOWS:
            self._killpg()  # líder já saiu, mas o grupo pode ter sobrado
        if self._job is not None:
            _k32.TerminateJobObject(self._job, 1)
            _k32.CloseHandle(self._job)
            self._job = None
        try:
            self.process.kill()
        except OSError:
            pass
        log.info("árvore do pid %s encerrada", self.pid)

    def _killpg(self):
        import signal
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def close(self):
        """Fim do uso: derruba o que sobrou da árvore, fecha pipes e sai do registro."""
        self.kill()
        try:
            self.process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("pid %s não saiu depois do kill", self.pid)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        if self.returncode is None:
            self.returncode = self.process.returncode
        with _registry_lock:
            group = _registry.get(self.tag)
            if group is not None:
                group.discard(self)
                if not group:
                    del _registry[self.tag]


def running(tag=None):
    """PIDs dos CliRun vivos no registro (de uma `tag` ou de todos)."""
    with _registry_lock:
        groups = [_registry.get(tag, set())] if tag is not None else list(_registry.values())
        return sorted(run.pid for group in groups for run in group)


def kill_tag(tag):
    """Derruba as árvores de uma tag (um chat). Devolve quantas."""
    with _registry_lock:
        victims = list(_registry.get(tag, ()))
    for run in victims:
        run.kill()
    return len(victims)


def kill_all():
    """Derruba todas as árvores registradas (desligamento do servidor). Devolve quantas."""
    with _registry_lock:
        victims = [run for group in _registry.values() for run in group]
    for run in victims:
        run.kill()
    return len(victims)


atexit.register(kill_all)
