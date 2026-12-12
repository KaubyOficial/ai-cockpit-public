"""Janela própria do cockpit (Story 8.5): Edge em modo app, sem barra de endereço nem abas.

`python -m cockpit open` sobe o servidor se preciso (o mesmo `up`) e, em vez do navegador padrão,
abre `msedge.exe --app=<url> --user-data-dir=data\\janela --start-maximized`. O perfil próprio
deixa a janela separada do Edge de uso diário.

Medido neste PC (Edge 157): abrir de novo com o mesmo perfil NÃO reaproveita a janela (o Edge
avisa "abrindo em uma sessão existente" e cria uma 2ª). Por isso o "trazer para a frente" é
nosso: procura a janela visível `Chrome_WidgetWin_1` de título "AI Cockpit" cujo processo dono
foi iniciado com o nosso `--user-data-dir`, restaura se minimizada e a põe em primeiro plano.

Ícone: o Edge mostra o ícone dele na barra de tarefas e no Alt+Tab. Depois que a janela aparece
(e de novo a cada vez que ela é trazida para a frente ou recriada) `apply_icon` põe nela o
`scripts\\ai-cockpit.ico` (roxo/rosa, o do atalho do desktop): `WM_SETICON` grande e pequeno e,
pelo property store da janela, um AppUserModelID próprio + RelaunchCommand/IconResource/
DisplayNameResource, para a barra de tarefas agrupá-la à parte do Edge. Só `ctypes`.

Fechar a janela PARA o cockpit (decisão dele 11/11, inverte a regra antiga): `open` deixa um
vigia (`janela_watch.py`, processo escondido) que, sumida a janela e passada a carência, chama o
mesmo caminho do `down` (servidor + FCC/ai-memory que o cockpit subiu; externo nunca é tocado).
Só vale no modo janela: navegador padrão (sem Edge), aba comum ou `serve` puro nunca param sozinhos.
Aqui nunca se mata processo do Edge (nem por nome nem por PID).

Sem Edge: cai no navegador padrão e avisa (stderr e, escondido, uma janela).
Módulo leve: só `ctypes`/`winreg`; não importa `ai_fallback`.
"""
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from . import dialogs, paths
from .logsetup import get_logger

log = get_logger("janela")

ICON_NAME = "ai-cockpit.ico"
APP_ID = "AICockpit.App"
APP_NAME = "AI Cockpit"
TITLE = "AI Cockpit"
WINDOW_CLASS = "Chrome_WidgetWin_1"
PROFILE_NAME = "janela"
APP_PATHS_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
SHOW_TIMEOUT = 20       # a janela nova leva alguns segundos para aparecer
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

FALLBACK_NOTE = ("O Microsoft Edge não foi encontrado neste PC; abri o cockpit no navegador padrão. "
                 "Para ter a janela própria, instale o Edge (confira com: python -m cockpit doctor --setup).")


def profile_dir():
    """Perfil do Edge só do cockpit (fora do git: `data/` está no .gitignore)."""
    return paths.data_dir() / PROFILE_NAME


# ---------------------------------------------------------------- achar o Edge

def _registry_edge():
    """`msedge.exe` registrado em App Paths (HKLM, depois HKCU), ou None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, APP_PATHS_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if value and Path(os.path.expandvars(str(value))).is_file():
            return os.path.expandvars(str(value))
    return None


def find_edge(registry=None, environ=None, which=None):
    """Caminho do `msedge.exe` ou None: App Paths, `%ProgramFiles(x86)%`, `%ProgramFiles%`, PATH."""
    env = os.environ if environ is None else environ
    found = (registry or _registry_edge)()
    if found:
        return str(found)
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = env.get(var)
        if base:
            candidate = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.is_file():
                return str(candidate)
    return (which or shutil.which)("msedge")


# ---------------------------------------------------------------- achar e focar a janela

def _process_commandline(pid):
    """Linha de comando do processo `pid` (PowerShell/CIM, ~1 s), ou "" se não deu para ler."""
    script = (f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine")
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, timeout=30, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode("utf-8", errors="replace").strip() if done.returncode == 0 else ""


def _candidate_windows():
    """[(hwnd, pid)] das janelas visíveis `Chrome_WidgetWin_1` com título exato "AI Cockpit"."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length != len(TITLE):
            return True
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        klass = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, klass, 64)
        if title.value == TITLE and klass.value == WINDOW_CLASS:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append((hwnd, pid.value))
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return found


def _same_dir(text, folder):
    return str(folder).lower() in text.lower().replace("/", "\\")


def find_window(profile=None, candidates=None, commandline=None):
    """HWND da janela do cockpit (a do NOSSO perfil), ou None. Outra janela com o mesmo título,
    de outro perfil, não conta."""
    if sys.platform != "win32" and candidates is None:
        return None
    folder = profile or profile_dir()
    read = commandline or _process_commandline
    cache = {}
    for hwnd, pid in (_candidate_windows() if candidates is None else candidates):
        if pid not in cache:
            cache[pid] = _same_dir(read(pid), folder)
        if cache[pid]:
            return hwnd
    return None


def focus_window(hwnd):
    """Restaura (se minimizada) e põe em primeiro plano. True se ficou na frente.
    O Windows barra `SetForegroundWindow` de quem não tem o foco; um toque de Alt libera."""
    import ctypes
    user32 = ctypes.windll.user32
    sw_restore, vk_menu, keyup = 9, 0x12, 0x2
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, sw_restore)
    user32.keybd_event(vk_menu, 0, 0, 0)
    user32.keybd_event(vk_menu, 0, keyup, 0)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    return user32.GetForegroundWindow() == hwnd


# ---------------------------------------------------------------- ícone do cockpit na janela

def icon_path():
    return paths.project_root() / "scripts" / ICON_NAME


def relaunch_command():
    """Comando que a barra de tarefas roda ao fixar a janela / pelo "Abrir nova janela"."""
    wscript = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "wscript.exe"
    return f'"{wscript}" //nologo "{paths.project_root() / "scripts" / "oculto.vbs"}" open'


def icon_properties():
    """Propriedades de AppUserModel da janela: as três do relançamento têm de vir juntas, senão o
    Windows ignora todas."""
    return {"id": APP_ID, "relaunch_command": relaunch_command(),
            "relaunch_icon": f"{icon_path()},0", "relaunch_name": APP_NAME}


class Win32Shell:
    """As chamadas Win32 do ícone (ctypes puro). Os testes trocam por um fake com os mesmos métodos."""

    WM_SETICON, WM_GETICON = 0x0080, 0x007F
    ICON_SMALL, ICON_BIG = 0, 1
    IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
    SMTO_ABORTIFHUNG = 0x2
    SM_CXICON, SM_CXSMICON = 11, 49
    VT_LPWSTR = 31
    FMTID_APPUSERMODEL = "9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"
    IID_PROPERTY_STORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"
    PIDS = {"relaunch_command": 2, "relaunch_icon": 3, "relaunch_name": 4, "id": 5}

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ct = ctypes
        self._wt = wintypes
        self._icons = {}   # (ico, grande, pequeno) -> (HICON grande, HICON pequeno); vivem com o processo
        self._applied = {}  # hwnd -> o que `WM_GETICON` devolveu logo depois do nosso `WM_SETICON`
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int,
                                      ctypes.c_int, wintypes.UINT]
        user32.SendMessageTimeoutW.restype = wintypes.LPARAM
        user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                               wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetDpiForWindow.restype = wintypes.UINT
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
        self.user32 = user32
        shell32 = ctypes.WinDLL("shell32")
        shell32.SHGetPropertyStoreForWindow.restype = ctypes.HRESULT
        shell32.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.c_void_p,
                                                        ctypes.POINTER(ctypes.c_void_p)]
        self.shell32 = shell32
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
        ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
        ole32.PropVariantClear.argtypes = [ctypes.c_void_p]
        self.ole32 = ole32

        class Guid(ctypes.Structure):
            _fields_ = [("data", ctypes.c_ubyte * 16)]

        class PropertyKey(ctypes.Structure):
            _fields_ = [("fmtid", Guid), ("pid", wintypes.DWORD)]

        class PropVariant(ctypes.Structure):
            _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                        ("r3", ctypes.c_ushort), ("ptr", ctypes.c_void_p), ("pad", ctypes.c_void_p)]

        self._Guid, self._Key, self._Var = Guid, PropertyKey, PropVariant

    def _guid(self, text):
        import uuid
        return self._Guid.from_buffer_copy(uuid.UUID(text).bytes_le)

    def _key(self, name):
        return self._Key(self._guid(self.FMTID_APPUSERMODEL), self.PIDS[name])

    def _dpi_size(self, hwnd, metric):
        dpi = self.user32.GetDpiForWindow(hwnd)
        if dpi:
            return self.user32.GetSystemMetricsForDpi(metric, dpi)
        return self.user32.GetSystemMetrics(metric)

    def load_icons(self, hwnd, ico):
        """(grande, pequeno) HICON do .ico, no tamanho que a janela pede (DPI dela); em cache."""
        big, small = self._dpi_size(hwnd, self.SM_CXICON), self._dpi_size(hwnd, self.SM_CXSMICON)
        key = (str(ico), big, small)
        if key not in self._icons:
            handles = []
            for size in (big, small):
                handle = self.user32.LoadImageW(None, str(ico), self.IMAGE_ICON, size, size, self.LR_LOADFROMFILE)
                if not handle:
                    raise OSError(f"LoadImageW falhou para {ico} ({size}px)")
                handles.append(handle)
            self._icons[key] = tuple(handles)
        return self._icons[key]

    def _send(self, hwnd, message, wparam, lparam):
        result = self._ct.c_size_t(0)
        ok = self.user32.SendMessageTimeoutW(hwnd, message, wparam, lparam, self.SMTO_ABORTIFHUNG, 2000,
                                             self._ct.byref(result))
        if not ok:
            raise OSError("a janela não respondeu ao WM_SETICON/WM_GETICON")
        return result.value

    def set_icons(self, hwnd, ico):
        big, small = self.load_icons(hwnd, ico)
        self._send(hwnd, self.WM_SETICON, self.ICON_BIG, big)
        self._send(hwnd, self.WM_SETICON, self.ICON_SMALL, small)
        # O Chromium guarda uma cópia: o HICON devolvido pelo WM_GETICON NÃO é o que enviamos (medido).
        # O que vale como "ainda é o nosso" é o par devolvido logo depois do envio.
        self._applied[hwnd] = self.get_icons(hwnd)

    def get_icons(self, hwnd):
        """(HICON grande, HICON pequeno) que a janela tem agora."""
        return (self._send(hwnd, self.WM_GETICON, self.ICON_BIG, 0),
                self._send(hwnd, self.WM_GETICON, self.ICON_SMALL, 0))

    def icons_match(self, hwnd, ico):
        """True se a janela ainda tem os ícones que nós pusemos (o Edge pode trocá-los pelo favicon)."""
        return hwnd in self._applied and self.get_icons(hwnd) == self._applied[hwnd]

    # ---- property store da janela (IPropertyStore: Release = 2, GetValue = 5, SetValue = 6, Commit = 7)

    def _call(self, obj, index, restype, *args):
        """Chama o método `index` da vtable de `obj`; `args` = [(tipo, valor)]."""
        ct = self._ct
        vtable = ct.cast(ct.cast(obj, ct.POINTER(ct.c_void_p))[0], ct.POINTER(ct.c_void_p))
        proto = ct.WINFUNCTYPE(restype, ct.c_void_p, *[kind for kind, _v in args])
        return proto(vtable[index])(obj, *[value for _k, value in args])

    def _with_store(self, hwnd, work):
        ct = self._ct
        hr = self.ole32.CoInitializeEx(None, 2)           # 0 ou 1 (S_FALSE) pedem o CoUninitialize
        try:
            store = ct.c_void_p()
            self.shell32.SHGetPropertyStoreForWindow(hwnd, ct.byref(self._guid(self.IID_PROPERTY_STORE)),
                                                     ct.byref(store))
            try:
                return work(store.value)
            finally:
                self._call(store.value, 2, ct.c_ulong)    # Release
        finally:
            if hr in (0, 1):
                self.ole32.CoUninitialize()

    def set_properties(self, hwnd, props):
        ct = self._ct
        key_t, var_t = ct.POINTER(self._Key), ct.POINTER(self._Var)

        def work(store):
            for name in ("relaunch_command", "relaunch_icon", "relaunch_name", "id"):
                text = props[name]
                size = (len(text) + 1) * 2
                memory = self.ole32.CoTaskMemAlloc(size)
                if not memory:
                    raise MemoryError("CoTaskMemAlloc")
                ct.memmove(memory, ct.create_unicode_buffer(text), size)
                value = self._Var(self.VT_LPWSTR, 0, 0, 0, memory, None)
                try:
                    hr = self._call(store, 6, ct.c_long, (key_t, ct.byref(self._key(name))),
                                    (var_t, ct.byref(value)))
                finally:
                    self.ole32.PropVariantClear(ct.byref(value))   # libera `memory`
                if hr < 0:
                    raise OSError(f"SetValue({name}) falhou: 0x{hr & 0xFFFFFFFF:08X}")
            hr = self._call(store, 7, ct.c_long)
            if hr < 0:
                raise OSError(f"Commit falhou: 0x{hr & 0xFFFFFFFF:08X}")

        self._with_store(hwnd, work)

    def get_properties(self, hwnd):
        """{"id", "relaunch_command", "relaunch_icon", "relaunch_name"} que a janela tem agora."""
        ct = self._ct
        key_t, var_t = ct.POINTER(self._Key), ct.POINTER(self._Var)
        found = {}

        def work(store):
            for name in self.PIDS:
                value = self._Var()
                hr = self._call(store, 5, ct.c_long, (key_t, ct.byref(self._key(name))),
                                (var_t, ct.byref(value)))
                if hr >= 0 and value.vt == self.VT_LPWSTR and value.ptr:
                    found[name] = ct.wstring_at(value.ptr)
                self.ole32.PropVariantClear(ct.byref(value))

        self._with_store(hwnd, work)
        return found


_shell = None


def _default_shell():
    global _shell
    if _shell is None:
        _shell = Win32Shell()
    return _shell


def icon_applied(hwnd, shell=None):
    """True se a janela já tem o ícone do cockpit e o nosso AppUserModelID. Nunca levanta."""
    try:
        sh = shell or _default_shell()
        return sh.icons_match(hwnd, icon_path()) and sh.get_properties(hwnd).get("id") == APP_ID
    except Exception:  # noqa: BLE001 - a janela pode ter morrido no meio da leitura
        return False


def apply_icon(hwnd, shell=None):
    """Põe o ícone do cockpit na janela `hwnd` (ícones da janela + AppUserModelID e relançamento).
    Devolve {"icons": bool, "properties": bool}; nunca levanta (sem ícone o cockpit abre igual).
    Idempotente: se já está aplicado não toca em nada."""
    report = {"icons": False, "properties": False}
    if sys.platform != "win32" and shell is None:
        return report
    ico = icon_path()
    if not ico.is_file():
        log.warning("ícone do cockpit ausente: %s", ico)
        return report
    try:
        sh = shell or _default_shell()
    except Exception as exc:  # noqa: BLE001
        log.warning("sem acesso ao Win32 para o ícone (%s)", type(exc).__name__)
        return report
    if icon_applied(hwnd, sh):
        return {"icons": True, "properties": True}
    try:
        sh.set_icons(hwnd, ico)
        report["icons"] = True
    except Exception as exc:  # noqa: BLE001
        log.warning("ícone da janela %s não aplicado: %s: %s", hwnd, type(exc).__name__, exc)
    try:
        sh.set_properties(hwnd, icon_properties())
        report["properties"] = True
    except Exception as exc:  # noqa: BLE001
        log.warning("AppUserModelID da janela %s não aplicado: %s: %s", hwnd, type(exc).__name__, exc)
    return report


def window_exists(hwnd):
    """A janela `hwnd` ainda existe, está visível (minimizada conta) e ainda é janela do Edge/Chromium."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    klass = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, klass, 64)
    return klass.value == WINDOW_CLASS


# ---------------------------------------------------------------- abrir

def app_argv(edge, url, profile=None):
    return [edge, f"--app={url}", f"--user-data-dir={profile or profile_dir()}", "--start-maximized",
            "--no-first-run", "--no-default-browser-check"]


def _spawn(argv):
    kwargs = {"creationflags": DETACHED | NEW_GROUP} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, shell=False, close_fds=True, **kwargs)


def _notify(text, hidden, out):
    print(f"aviso: {text}", file=out)
    if hidden:
        dialogs.message_box(TITLE, text, "warning")


def open_app(url, *, hidden=False, out=None, edge=None, finder=None, focuser=None, spawner=None,
             browser=None, timeout=SHOW_TIMEOUT, icon_applier=None):
    """Abre a janela do cockpit, ou só a traz para a frente se já existe. Devolve
    "focada" | "aberta" | "navegador" (sem Edge). Nunca levanta."""
    out = out or sys.stderr
    folder = profile_dir()
    find = finder or (lambda: find_window(folder))
    focus = focuser or focus_window
    set_icon = icon_applier or apply_icon
    existing = find()
    if existing:
        set_icon(existing)
        focus(existing)
        print("AI Cockpit: janela já aberta, trazida para a frente", file=out)
        return "focada"
    exe = edge or find_edge()
    if not exe:
        (browser or webbrowser.open)(url)
        _notify(FALLBACK_NOTE, hidden, out)
        return "navegador"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (spawner or _spawn)(app_argv(exe, url, folder))
    except OSError as exc:
        (browser or webbrowser.open)(url)
        _notify(f"Não consegui abrir a janela própria ({type(exc).__name__}: {exc}); "
                "abri o cockpit no navegador padrão.", hidden, out)
        return "navegador"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        shown = find()
        if shown:
            set_icon(shown)
            focus(shown)
            return "aberta"
        time.sleep(0.4)
    _notify(f"O Edge foi chamado, mas a janela não apareceu em {timeout}s. "
            "Se ela abrir depois, é a do cockpit; senão rode: python -m cockpit open", hidden, out)
    return "aberta"
