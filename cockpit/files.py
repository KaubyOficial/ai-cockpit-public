"""Arquivos do projeto para o editor da tela (Story 5.4) — funções puras, sem HTTP.

Regra de ouro (NFR3): tudo fica preso na pasta `root` (a `project_dir` do painel).
O caminho relativo é validado no texto (sem `..`, sem absoluto, sem `:`) e depois
RESOLVIDO com links simbólicos e junções seguidos; se o destino real sair de `root`
(ou cair em `~\\.secrets`), é recusado. Gravar é sempre temporário + fsync + troca,
com bytes — nunca `write_text`.
"""
import codecs
import os
import shutil
import subprocess
from pathlib import Path

from . import chats, keys

MAX_TEXT_BYTES = 2 * 1024 * 1024
SNIFF_BYTES = 8192
MAX_ENTRIES = 2000
IGNORED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})
OUTSIDE_MESSAGE = "fora da pasta do projeto"
_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                       *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))})
_CMD_DANGEROUS = '&|<>^%!"'
_MTIME_TOLERANCE = 1e-6


class FileError(Exception):
    """Pedido recusado; `status` é o código HTTP, `extra` entra no JSON de erro."""

    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


# ---------------------------------------------------------------- caminhos

def _secrets_dir() -> Path:
    return Path(os.path.expanduser("~")) / ".secrets"


def _inside(path: Path, base: Path) -> bool:
    try:
        return path == base or path.is_relative_to(base)
    except ValueError:
        return False


def _in_secrets(path: Path) -> bool:
    secrets = _secrets_dir()
    candidates = {secrets}
    try:
        candidates.add(secrets.resolve())
    except OSError:
        pass
    return any(_inside(path, c) for c in candidates)


def resolve_root(root) -> Path:
    """Pasta do projeto já resolvida. 400 se não for um diretório absoluto aceitável."""
    if not isinstance(root, str) or not root.strip():
        raise FileError(400, "informe 'root' (pasta do projeto)")
    if "\x00" in root:
        raise FileError(400, "'root' inválido")
    if not os.path.isabs(root) or not Path(root).drive:
        raise FileError(400, "'root' deve ser um caminho absoluto")
    try:
        resolved = Path(os.path.realpath(root, strict=True))
    except (OSError, ValueError):
        raise FileError(400, "'root' não existe") from None
    if not resolved.is_dir():
        raise FileError(400, "'root' não é uma pasta")
    if resolved.parent == resolved:
        raise FileError(400, "'root' não pode ser a raiz do disco")
    if _in_secrets(resolved):
        raise FileError(400, "'root' não pode ser a pasta de chaves")
    return resolved


def clean_rel(path) -> str:
    """Valida o caminho relativo pelo texto e devolve-o com `/` (vazio = a própria raiz)."""
    if path is None:
        return ""
    if not isinstance(path, str):
        raise FileError(400, "'path' deve ser texto")
    if "\x00" in path:
        raise FileError(400, "'path' inválido")
    text = path.replace("\\", "/")
    if ":" in text:
        raise FileError(400, "'path' não pode ter ':' (letra de unidade ou fluxo alternativo)")
    if text.startswith("/"):
        raise FileError(400, "'path' deve ser relativo")
    parts = []
    for seg in text.split("/"):
        if seg in ("", "."):
            continue
        if seg == ".." or seg.rstrip(". ") == "":
            raise FileError(400, "'path' não pode ter '..'")
        if seg.split(".")[0].rstrip(" ").upper() in _RESERVED:
            raise FileError(400, "'path' tem nome reservado do Windows")
        if any(ord(c) < 32 for c in seg) or any(c in seg for c in '<>"|?*'):
            raise FileError(400, "'path' tem caracteres inválidos")
        parts.append(seg)
    return "/".join(parts)


def resolve_target(root, path):
    """(root resolvido, destino resolvido, rel limpo). 400 texto ruim; 403 fora da pasta."""
    root_path = resolve_root(root)
    rel = clean_rel(path)
    joined = root_path.joinpath(*rel.split("/")) if rel else root_path
    try:
        target = Path(os.path.realpath(joined))
    except (OSError, ValueError):
        raise FileError(400, "'path' inválido") from None
    if not _inside(target, root_path) or _in_secrets(target):
        raise FileError(403, OUTSIDE_MESSAGE)
    return root_path, target, rel


# ---------------------------------------------------------------- listar / ler

def _entry_allowed(entry, root_path: Path) -> bool:
    """Link/junção que aponta para fora da pasta (ou para ~\\.secrets) não aparece."""
    try:
        if not (entry.is_symlink() or entry.is_junction()):
            return True
        real = Path(os.path.realpath(entry.path))
    except (OSError, ValueError):
        return False
    return _inside(real, root_path) and not _in_secrets(real)


def list_dir(root_path: Path, target: Path, rel: str) -> dict:
    rows = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                if entry.name in IGNORED_DIRS or not _entry_allowed(entry, root_path):
                    continue
                try:
                    is_dir = entry.is_dir()
                    info = entry.stat()
                except OSError:
                    continue
                rows.append({"name": entry.name, "type": "dir" if is_dir else "file",
                             "size": None if is_dir else info.st_size, "mtime": info.st_mtime})
    except PermissionError:
        raise FileError(403, "sem permissão para ler a pasta") from None
    rows.sort(key=lambda r: (r["type"] != "dir", r["name"].lower(), r["name"]))
    truncated = len(rows) > MAX_ENTRIES
    return {"type": "dir", "root": str(root_path), "path": rel,
            "entries": rows[:MAX_ENTRIES], "truncated": truncated}


def _load_text(target: Path) -> dict:
    """Estado do arquivo para ler/salvar: size, mtime, binary, truncated, content."""
    try:
        with open(target, "rb") as handle:
            info = os.fstat(handle.fileno())
            head = handle.read(SNIFF_BYTES)
            if b"\x00" in head:
                return {"size": info.st_size, "mtime": info.st_mtime, "binary": True,
                        "truncated": False, "content": None}
            data = head + handle.read(MAX_TEXT_BYTES + 1 - len(head))
    except PermissionError:
        raise FileError(403, "sem permissão para ler o arquivo") from None
    except OSError as exc:
        raise FileError(500, f"não foi possível ler o arquivo ({exc.strerror or exc})") from None
    truncated = info.st_size > MAX_TEXT_BYTES or len(data) > MAX_TEXT_BYTES
    if truncated:
        data = data[:MAX_TEXT_BYTES]
    try:
        # incremental: um caractere cortado no fim do pedaço não conta como inválido
        text = codecs.getincrementaldecoder("utf-8")("strict").decode(data, final=not truncated)
    except UnicodeDecodeError:
        return {"size": info.st_size, "mtime": info.st_mtime, "binary": True,
                "truncated": False, "content": None}
    return {"size": info.st_size, "mtime": info.st_mtime, "binary": False,
            "truncated": truncated, "content": text}


def read_file(target: Path, rel: str) -> dict:
    state = _load_text(target)
    reason = None
    readonly = False
    content = state["content"]
    if state["binary"]:
        readonly, reason = True, "arquivo binário"
    elif state["truncated"]:
        readonly, reason = True, "arquivo maior que 2 MB — só leitura"
    if content is not None and keys.mask_secrets(content) != content:
        # a tela nunca mostra chave conhecida; gravar o texto mascarado estragaria o arquivo
        content = keys.mask_secrets(content)
        readonly, reason = True, "contém uma chave conhecida (mascarada) — só leitura"
    return {"type": "file", "path": rel, "size": state["size"], "mtime": state["mtime"],
            "binary": state["binary"], "readonly": readonly, "truncated": state["truncated"],
            "reason": reason, "content": content}


def get(root, path) -> dict:
    """GET /api/files: lista a pasta ou lê o arquivo."""
    root_path, target, rel = resolve_target(root, path)
    if not os.path.exists(target):
        raise FileError(404, "não encontrado")
    if target.is_dir():
        return list_dir(root_path, target, rel)
    if not target.is_file():
        raise FileError(400, "não é arquivo nem pasta comum")
    return read_file(target, rel)


# ---------------------------------------------------------------- salvar

def _number(value, name, integer=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
        raise FileError(400, f"'{name}' deve ser número ou null")
    return value


def save(root, path, content, expected_mtime=None, expected_size=None, force=False) -> dict:
    """PUT /api/files: grava de forma atômica. 409 se o arquivo mudou no disco."""
    if not isinstance(content, str):
        raise FileError(400, "'content' deve ser texto")
    if not isinstance(force, bool):
        raise FileError(400, "'force' deve ser true/false")
    expected_mtime = _number(expected_mtime, "expected_mtime")
    expected_size = _number(expected_size, "expected_size", integer=True)
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise FileError(400, "'content' tem caracteres que não cabem em UTF-8") from None
    if len(data) > MAX_TEXT_BYTES:
        raise FileError(413, "conteúdo passa de 2 MB")
    root_path, target, rel = resolve_target(root, path)
    if not rel:
        raise FileError(400, "'path' deve apontar para um arquivo")
    if os.path.lexists(target):
        if target.is_dir():
            raise FileError(400, "'path' é uma pasta")
        if not target.is_file():
            raise FileError(400, "não é um arquivo comum")
        state = _load_text(target)
        if state["binary"]:
            raise FileError(403, "não é possível salvar sobre arquivo binário")
        if state["truncated"]:
            raise FileError(403, "não é possível salvar sobre arquivo maior que 2 MB")
        changed = ((expected_mtime is not None
                    and abs(state["mtime"] - expected_mtime) > _MTIME_TOLERANCE)
                   or (expected_size is not None and state["size"] != expected_size))
        if changed and not force:
            raise FileError(409, "o arquivo mudou no disco desde que abriu", conflict=True,
                            mtime=state["mtime"], size=state["size"])
    else:
        if (expected_mtime is not None or expected_size is not None) and not force:
            raise FileError(409, "o arquivo foi apagado do disco desde que abriu", conflict=True,
                            mtime=None, size=None)
        if not target.parent.is_dir():
            raise FileError(400, "a pasta de destino não existe")
    try:
        chats._atomic_write(target, data)
        info = os.stat(target)
    except PermissionError:
        raise FileError(403, "sem permissão para gravar") from None
    except OSError as exc:
        raise FileError(500, "não foi possível gravar; o arquivo original ficou intacto"
                        + (f" ({exc.strerror})" if exc.strerror else "")) from None
    return {"path": rel, "size": info.st_size, "mtime": info.st_mtime}


# ---------------------------------------------------------------- abrir no editor

def find_editor():
    """(nome, caminho) do Cursor ou do VS Code; None se não achar nenhum.
    Prefere o .exe direto: um .cmd passa pelo cmd.exe e `& | ^ %` virariam comando."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        exe = Path(local) / "Programs" / "cursor" / "Cursor.exe"
        if exe.is_file():
            return "cursor", str(exe)
    for name in ("cursor", "code"):
        found = shutil.which(name)
        if found:
            return name, found
    return None


def launch(args, use_cmd=False) -> None:
    """Abre o processo solto (sem esperar, sem console, sem shell)."""
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | (
            subprocess.CREATE_NO_WINDOW if use_cmd else subprocess.DETACHED_PROCESS)
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, shell=False,
                     creationflags=flags)


def open_in_editor(root, path=None) -> dict:
    """POST /api/open-in-editor: abre a pasta (ou o arquivo) no Cursor, senão no VS Code."""
    _, target, _ = resolve_target(root, path)
    if not os.path.exists(target):
        raise FileError(404, "não encontrado")
    editor = find_editor()
    if editor is None:
        raise FileError(404, "Cursor/VS Code não encontrado")
    name, exe = editor
    is_cmd = exe.lower().endswith((".cmd", ".bat"))
    shown = str(target)
    if is_cmd and any(c in shown for c in _CMD_DANGEROUS):
        raise FileError(400, f"o caminho tem caractere que o cmd.exe interpretaria ({_CMD_DANGEROUS})")
    try:
        launch([exe, shown], is_cmd)
    except OSError as exc:
        raise FileError(500, f"não foi possível abrir o editor ({exc.strerror or exc})") from None
    return {"opened": True, "editor": name, "target": shown}
