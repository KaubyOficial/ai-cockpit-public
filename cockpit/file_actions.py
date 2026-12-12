"""Ações do botão direito na árvore de arquivos (Story 9.3): criar, renomear, copiar, mover, apagar (Lixeira),
revelar, abrir com…, abrir no navegador, abrir no terminal, achar referências e histórico do git.

São ações DELE (o dono, pela tela), valem em qualquer modo do chat. Todas passam pelas mesmas travas do
`files.py` (`resolve_target`: presas na pasta do projeto, sem `~\\.secrets`, sem `..`, sem nome reservado do
Windows). Nenhum caminho do usuário passa por shell: os programas abrem por lista de argumentos, sem cmd.exe.
Erros = `files.FileError` (o servidor devolve o JSON de erro); nome inválido ou já existente recusa e nada é feito.
"""
import ctypes
import os
import re
import shutil
import subprocess
import webbrowser
from pathlib import Path

from . import files, keys
from .files import FileError

MAX_NAME = 255
MAX_REF_FILES = 6000
MAX_REF_RESULTS = 200
MAX_HISTORY = 100
REF_SNIPPET = 160
GIT_TIMEOUT = 20
_HEX_REV = re.compile(r"[0-9a-fA-F]{7,40}")


# ---------------------------------------------------------------- nomes e caminhos

def check_name(name) -> str:
    """Um nome só (sem pasta). Recusa o que o Windows não aceita; nunca corrige em silêncio."""
    if not isinstance(name, str) or not name.strip():
        raise FileError(400, "informe o nome")
    if name != name.strip():
        raise FileError(400, "o nome não pode começar nem terminar com espaço")
    if any(c in name for c in "/\\"):
        raise FileError(400, "o nome não pode ter / ou \\")
    if name.endswith("."):
        raise FileError(400, "o nome não pode terminar com ponto (o Windows o apagaria)")
    if len(name) > MAX_NAME:
        raise FileError(400, f"o nome passa de {MAX_NAME} caracteres")
    cleaned = files.clean_rel(name)  # ':' , '..', reservados (CON, NUL…), < > " | ? * e controles
    if cleaned != name:
        raise FileError(400, "nome inválido")
    return name


def _join(parent_rel: str, name: str) -> str:
    return f"{parent_rel}/{name}" if parent_rel else name


def _parent_rel(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _need_rel(rel, what="'rel'") -> str:
    if not isinstance(rel, str):
        raise FileError(400, f"informe {what}")
    return rel


def _existing(root, rel, allow_root=False):
    """(root, destino resolvido, rel limpo) de algo que já existe. A raiz só entra se `allow_root`."""
    root_path, target, clean = files.resolve_target(root, _need_rel(rel))
    if not clean and not allow_root:
        raise FileError(400, "isso não vale para a pasta raiz do projeto")
    if not os.path.lexists(target):
        raise FileError(404, "não encontrado")
    return root_path, target, clean


def _refuse_links(root_path: Path, clean: str) -> None:
    """Link simbólico ou junção não é movido/apagado por aqui (o destino real pode ser outro lugar)."""
    if not clean:
        return
    path = root_path.joinpath(*clean.split("/"))
    if os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
        raise FileError(400, "é um link (atalho de pasta): mexa nele pelo Explorador")


# ---------------------------------------------------------------- criar / renomear / copiar / mover

def new(root, rel, kind="file") -> dict:
    if kind not in ("file", "dir"):
        raise FileError(400, "'kind' deve ser 'file' ou 'dir'")
    _need_rel(rel)
    clean = files.clean_rel(rel)
    if not clean:
        raise FileError(400, "informe o nome")
    check_name(clean.rsplit("/", 1)[-1])
    root_path, target, clean = files.resolve_target(root, clean)
    if os.path.lexists(target):
        raise FileError(409, "já existe um arquivo ou pasta com esse nome", conflict=True)
    if not target.parent.is_dir():
        raise FileError(400, "a pasta de destino não existe")
    try:
        if kind == "dir":
            target.mkdir()
        else:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            os.close(fd)
    except FileExistsError:
        raise FileError(409, "já existe um arquivo ou pasta com esse nome", conflict=True) from None
    except PermissionError:
        raise FileError(403, "sem permissão para criar aqui") from None
    except OSError as exc:
        raise FileError(500, f"não foi possível criar ({exc.strerror or exc})") from None
    return {"path": clean, "kind": kind}


def rename(root, rel, to) -> dict:
    """`to` = só o NOVO NOME (a pasta continua a mesma)."""
    root_path, target, clean = _existing(root, rel)
    _refuse_links(root_path, clean)
    check_name(to)
    new_rel = _join(_parent_rel(clean), to)
    if new_rel == clean:
        raise FileError(400, "o nome é o mesmo")
    _, checked, new_rel = files.resolve_target(root, new_rel)  # a trava (o realpath do Windows acerta a caixa das letras)
    new_target = target.parent / to  # o nome pedido, com as letras como ele escreveu
    if os.path.lexists(checked) and os.path.normcase(str(checked)) != os.path.normcase(str(target)):
        raise FileError(409, "já existe um arquivo ou pasta com esse nome", conflict=True)
    try:
        os.rename(target, new_target)  # só muda o nome (mudar só a caixa das letras também vale no Windows)
    except PermissionError:
        raise FileError(403, "sem permissão, ou o arquivo está aberto em outro programa") from None
    except OSError as exc:
        raise FileError(500, f"não foi possível renomear ({exc.strerror or exc})") from None
    return {"path": new_rel, "from": clean}


def _dest(root, rel, to):
    """(origem, rel limpo, pasta de destino resolvida, rel da pasta, nome). `to` = pasta de destino ('' = raiz)."""
    root_path, src, clean = _existing(root, rel)
    _refuse_links(root_path, clean)
    dest_root, dest_dir, dest_rel = files.resolve_target(root, to if isinstance(to, str) else "")
    if not dest_dir.is_dir():
        raise FileError(400, "o destino não é uma pasta")
    name = clean.rsplit("/", 1)[-1]
    if src.is_dir() and (dest_dir == src or dest_dir.is_relative_to(src)):
        raise FileError(400, "não dá para pôr uma pasta dentro dela mesma")
    return src, clean, dest_dir, dest_rel, name


def _copy_name(dest_dir: Path, name: str) -> str:
    """Na mesma pasta: 'a.md' -> 'a (cópia).md', 'a (cópia 2).md'…"""
    stem, dot, ext = name.rpartition(".") if "." in name.strip(".") else (name, "", "")
    for n in range(1, 1000):
        tag = " (cópia)" if n == 1 else f" (cópia {n})"
        cand = f"{stem}{tag}{dot}{ext}"
        if not os.path.lexists(dest_dir / cand):
            return cand
    raise FileError(409, "já existem cópias demais com esse nome", conflict=True)


def copy(root, rel, to) -> dict:
    src, clean, dest_dir, dest_rel, name = _dest(root, rel, to)
    if os.path.lexists(dest_dir / name):
        if os.path.normcase(str(dest_dir)) == os.path.normcase(str(src.parent)):
            name = _copy_name(dest_dir, name)  # colar na mesma pasta faz uma cópia com outro nome
        else:
            raise FileError(409, "já existe um arquivo ou pasta com esse nome no destino", conflict=True)
    new_rel = _join(dest_rel, name)
    files.resolve_target(root, new_rel)  # confere a trava com o nome final
    check_name(name)
    dst = dest_dir / name
    try:
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)
    except shutil.Error as exc:
        raise FileError(500, f"não foi possível copiar tudo ({exc})") from None
    except PermissionError:
        raise FileError(403, "sem permissão para copiar") from None
    except OSError as exc:
        raise FileError(500, f"não foi possível copiar ({exc.strerror or exc})") from None
    return {"path": new_rel, "from": clean}


def move(root, rel, to) -> dict:
    src, clean, dest_dir, dest_rel, name = _dest(root, rel, to)
    new_rel = _join(dest_rel, name)
    if new_rel == clean:
        raise FileError(400, "já está nessa pasta")
    if os.path.lexists(dest_dir / name):
        raise FileError(409, "já existe um arquivo ou pasta com esse nome no destino", conflict=True)
    files.resolve_target(root, new_rel)
    try:
        shutil.move(str(src), str(dest_dir / name))
    except PermissionError:
        raise FileError(403, "sem permissão, ou o arquivo está aberto em outro programa") from None
    except (OSError, shutil.Error) as exc:
        raise FileError(500, f"não foi possível mover ({getattr(exc, 'strerror', None) or exc})") from None
    return {"path": new_rel, "from": clean}


# ---------------------------------------------------------------- Lixeira

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint), ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p)]


_FO_DELETE = 3
# ALLOWUNDO = Lixeira; SILENT/NOERRORUI = sem janela de progresso/erro. SEM NOCONFIRMATION de propósito:
# se o Windows não puder reciclar (pasta enorme, Lixeira desligada), ele PERGUNTA em vez de apagar de vez em silêncio.
_FOF_FLAGS = 0x0040 | 0x0004 | 0x0400 | 0x4000  # ALLOWUNDO | SILENT | NOERRORUI | WANTNUKEWARNING


def _trash(path: str) -> None:
    """Manda para a Lixeira (SHFileOperationW, sem subprocesso). Levanta OSError se não conseguiu."""
    if os.name != "nt":
        raise OSError("a Lixeira só existe no Windows")
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = _FO_DELETE
    op.pFrom = path + "\0"  # a lista termina em duplo nulo (o ctypes põe o 2º)
    op.pTo = None
    op.fFlags = _FOF_FLAGS
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0 or op.fAnyOperationsAborted:
        raise OSError(f"o Windows não mandou para a Lixeira (código {code})")


def delete(root, rel) -> dict:
    root_path, target, clean = _existing(root, rel)
    _refuse_links(root_path, clean)
    try:
        _trash(str(target))
    except OSError as exc:
        raise FileError(500, f"não foi possível mandar para a Lixeira ({exc})") from None
    if os.path.lexists(target):
        raise FileError(500, "o item continua no disco; nada foi apagado")
    return {"path": clean, "trashed": True}


# ---------------------------------------------------------------- abrir fora do cockpit (processos soltos, sem shell)

def _spawn(args, cwd=None, new_console=False) -> None:
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | (
            subprocess.CREATE_NEW_CONSOLE if new_console else subprocess.DETACHED_PROCESS)
    subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, shell=False, creationflags=flags)


def _open_url(url: str) -> bool:
    return webbrowser.open(url)


def _launch(what, fn):
    try:
        fn()
    except OSError as exc:
        raise FileError(500, f"não foi possível abrir {what} ({exc.strerror or exc})") from None


def reveal(root, rel="") -> dict:
    """Explorador com o item selecionado (`explorer /select,<caminho>`); a raiz só abre a pasta."""
    _, target, clean = _existing(root, rel, allow_root=True)
    args = ["explorer.exe", str(target)] if not clean else ["explorer.exe", "/select," + str(target)]
    _launch("o Explorador", lambda: _spawn(args))
    return {"opened": True, "target": str(target)}


def open_with(root, rel) -> dict:
    """Diálogo "Abrir com" do Windows (rundll32 shell32,OpenAs_RunDLL)."""
    _, target, _ = _existing(root, rel)
    if not target.is_file():
        raise FileError(400, "'Abrir com' vale só para arquivo")
    _launch("o diálogo Abrir com", lambda: _spawn(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", str(target)]))
    return {"opened": True, "target": str(target)}


def open_browser(root, rel) -> dict:
    """Abre o arquivo no navegador padrão (endereço file://)."""
    _, target, _ = _existing(root, rel)
    if not target.is_file():
        raise FileError(400, "'Abrir no navegador' vale só para arquivo")
    try:
        ok = _open_url(target.as_uri())
    except OSError as exc:
        raise FileError(500, f"não foi possível abrir o navegador ({exc.strerror or exc})") from None
    if not ok:
        raise FileError(500, "não achei um navegador padrão")
    return {"opened": True, "target": str(target)}


def terminal(root, rel="") -> dict:
    """Windows Terminal na pasta (do arquivo, ou a própria pasta); sem `wt`, o PowerShell numa janela nova."""
    _, target, _ = _existing(root, rel, allow_root=True)
    folder = target if target.is_dir() else target.parent
    wt = shutil.which("wt")
    if wt:
        _launch("o Windows Terminal", lambda: _spawn([wt, "-d", str(folder)]))
        used = "wt"
    else:
        ps = shutil.which("powershell") or "powershell.exe"
        _launch("o PowerShell", lambda: _spawn([ps, "-NoExit"], cwd=str(folder), new_console=True))  # a pasta vai por cwd, não por texto de comando
        used = "powershell"
    return {"opened": True, "terminal": used, "folder": str(folder)}


# ---------------------------------------------------------------- achar referências

def _is_text(path: Path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(files.SNIFF_BYTES)
            if b"\0" in head:
                return None
            rest = fh.read(files.MAX_TEXT_BYTES - len(head) + 1)
    except OSError:
        return None
    data = head + rest
    if len(data) > files.MAX_TEXT_BYTES:
        return None
    return data.decode("utf-8", errors="replace")


def refs(root, rel, q=None) -> dict:
    """Arquivos da pasta que citam um texto. Arquivo: procura o NOME dele na raiz inteira (ou `q`).
    Pasta: procura `q` dentro dela ("Achar nesta pasta"). Ignora .git/node_modules/.venv, binários e links."""
    root_path, target, clean = _existing(root, rel, allow_root=True)
    if q is not None and not isinstance(q, str):
        raise FileError(400, "'q' deve ser texto")
    if target.is_dir():
        needle, scope, scope_rel = (q or "").strip(), target, clean
        if not needle:
            raise FileError(400, "informe o texto a procurar")
    else:
        needle = (q or "").strip() or target.name
        scope, scope_rel = root_path, ""
    low = needle.lower()
    results, scanned, truncated = [], 0, False
    for dirpath, dirnames, filenames in os.walk(scope, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in files.IGNORED_DIRS
                             and not os.path.islink(os.path.join(dirpath, d))
                             and not files._in_secrets(Path(dirpath) / d))
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if os.path.islink(full) or full == target:
                continue
            scanned += 1
            if scanned > MAX_REF_FILES:
                truncated = True
                break
            text = _is_text(full)
            if text is None or low not in text.lower():
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if low in line.lower():
                    shown = keys.mask_secrets(line.strip())[:REF_SNIPPET]
                    path = full.relative_to(root_path).as_posix()
                    results.append({"path": path, "line": number, "text": shown})
                    break  # 1 linha por arquivo basta para o clique
            if len(results) >= MAX_REF_RESULTS:
                truncated = True
                break
        if truncated:
            break
    return {"query": needle, "scope": scope_rel, "results": results, "truncated": truncated}


# ---------------------------------------------------------------- histórico (git)

def _git(root_path: Path, *args, binary=False):
    git = shutil.which("git")
    if not git:
        raise FileError(404, "git não encontrado")
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat")
    try:
        done = subprocess.run([git, "-c", "core.quotepath=false", *args], cwd=str(root_path), env=env,
                              capture_output=True, timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise FileError(500, "o git demorou demais") from None
    except OSError as exc:
        raise FileError(500, f"não foi possível rodar o git ({exc.strerror or exc})") from None
    return done.returncode, done.stdout if binary else done.stdout.decode("utf-8", errors="replace"), \
        done.stderr.decode("utf-8", errors="replace").strip()


def history(root, rel) -> dict:
    """Commits do arquivo (`git log --follow`). Fora de repositório git: 'sem histórico'."""
    root_path, _, clean = files.resolve_target(root, _need_rel(rel))
    if not clean:
        raise FileError(400, "informe um arquivo")
    code, out, _ = _git(root_path, "rev-parse", "--is-inside-work-tree")
    if code != 0 or out.strip() != "true":
        return {"git": False, "message": "sem histórico (não é repositório git)", "commits": []}
    code, out, err = _git(root_path, "log", "--follow", f"-n{MAX_HISTORY}",
                          "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s", "--", clean)
    if code != 0:
        raise FileError(500, "o git não leu o histórico" + (f": {err[:200]}" if err else ""))
    commits = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 5:
            commits.append({"rev": parts[0], "short": parts[1], "author": parts[2], "date": parts[3], "subject": parts[4]})
    message = "" if commits else "o git não tem commits deste arquivo (ainda não foi commitado?)"
    return {"git": True, "message": message, "commits": commits}


def at(root, rel, rev) -> dict:
    """Conteúdo do arquivo num commit (só texto, até 2 MB, chaves conhecidas mascaradas)."""
    root_path, _, clean = files.resolve_target(root, _need_rel(rel))
    if not clean:
        raise FileError(400, "informe um arquivo")
    if not isinstance(rev, str) or not _HEX_REV.fullmatch(rev):
        raise FileError(400, "'rev' deve ser o código do commit (7 a 40 letras/números hex)")
    code, out, err = _git(root_path, "show", f"{rev}:./{clean}", binary=True)
    if code != 0:
        raise FileError(404, "esse arquivo não existia nesse commit com esse nome")
    if b"\0" in out[:files.SNIFF_BYTES]:
        raise FileError(400, "arquivo binário: não dá para mostrar")
    if len(out) > files.MAX_TEXT_BYTES:
        raise FileError(413, "versão maior que 2 MB")
    text = out.decode("utf-8", errors="replace")
    return {"path": clean, "rev": rev, "content": keys.mask_secrets(text)}


# ---------------------------------------------------------------- despacho do servidor

def run_post(action, body) -> dict:
    root = body.get("root")
    rel = body.get("rel")
    if action == "new":
        return new(root, rel, body.get("kind", "file"))
    if action == "rename":
        return rename(root, rel, body.get("to"))
    if action == "delete":
        return delete(root, rel)
    if action == "copy":
        return copy(root, rel, body.get("to", ""))
    if action == "move":
        return move(root, rel, body.get("to", ""))
    if action == "reveal":
        return reveal(root, rel if rel is not None else "")
    if action == "open-with":
        return open_with(root, rel)
    if action == "open-browser":
        return open_browser(root, rel)
    if action == "terminal":
        return terminal(root, rel if rel is not None else "")
    raise FileError(404, "ação desconhecida")


LAUNCHERS = frozenset({"reveal", "open-with", "open-browser", "terminal"})


def run_get(action, query) -> dict:
    root = query.get("root", [None])[-1]
    rel = query.get("rel", [""])[-1]
    if action == "refs":
        qs = query.get("q")
        return refs(root, rel, qs[-1] if qs else None)
    if action == "history":
        return history(root, rel)
    if action == "at":
        return at(root, rel, query.get("rev", [None])[-1])
    raise FileError(404, "ação desconhecida")
