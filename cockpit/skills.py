"""Skills e comandos do Claude Code que o cockpit enxerga (Story 8.6).

Duas funções públicas:

- `list_skills(folder)`: o que aparece quando ele digita `/` no campo (`GET /api/skills?dir=`).
  Lê, SEM executar nada: `~\\.claude\\skills\\*\\SKILL.md` e `~\\.claude\\commands\\**\\*.md`
  (source `global`), `.claude\\commands|skills` da pasta e de TODAS as pastas acima, sem parar na
  raiz do git (source `projeto`; ver `claude_add_dirs`), e as skills dos plugins instalados
  (`installed_plugins.json` -> `plugin:skill`, source `global`). Subpasta de `commands` vira
  prefixo `pasta:nome`. Quem está mais perto da pasta do chat vence um nome repetido. Os
  comandos embutidos do Claude Code (`/clear`, `/compact`...) não têm arquivo e não entram.
- `expand(text, folder)`: para os backends que NÃO são o Claude Code (Codex, HTTP): `/nome resto`
  vira o texto da skill como instrução. O Claude Code recebe o `/nome` intacto (a CLI expande).

Medição que sustenta a regra de pastas (o Claude Code só procura
`.claude\\commands` até a raiz do repo git do cwd; um repo próprio como o `ai-cockpit` não
enxerga os comandos da pasta pai).

Módulo leve: só lê arquivos; não importa `ai_fallback`.
"""
import json
import os
import re
import threading
import time
from pathlib import Path

CACHE_TTL = 5.0                 # segundos: digitar "/" várias vezes não relê o disco
DESCRIPTION_MAX = 300
BODY_MAX = 60000                # a skill vira instrução de um backend de texto: teto de segurança
_NAME_RE = re.compile(r"^/([A-Za-z0-9][\w:.-]*)(?:\s+([\s\S]*))?$")
_cache = {}
_cache_lock = threading.Lock()

NOTE_INJECTED = ("A skill /{name} foi colocada como texto de instrução para {backend}: ferramentas "
                 "que ela cita (shell, conectores) podem não funcionar aqui.")


# ---------------------------------------------------------------- frontmatter

def _split_frontmatter(text):
    """(campos, corpo). Aceita `---` ... `---` e a variante dos comandos gerados deste projeto
    (campos soltos no topo, fechados por uma linha `---`, sem `---` de abertura)."""
    text = text.lstrip("﻿")
    lines = text.splitlines()
    if not lines:
        return {}, ""
    end = None
    if lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is None:
            return {}, text
        return _parse_fields(lines[1:end]), "\n".join(lines[end + 1:])
    for i in range(1, min(len(lines), 12)):
        if lines[i].strip() == "---" and re.match(r"^[A-Za-z_-]+\s*:", lines[0]):
            return _parse_fields(lines[:i]), "\n".join(lines[i + 1:])
    return {}, text


def _parse_fields(lines):
    """Campos `chave: valor` de topo; `|` e `>` (blocos indentados) viram uma linha de texto."""
    fields, i = {}, 0
    while i < len(lines):
        match = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", lines[i])
        i += 1
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in (" ", "\t")):
                block.append(lines[i].strip())
                i += 1
            value = " ".join(part for part in block if part)
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key] = value
    return fields


def _first_text_line(body):
    for line in body.splitlines():
        text = line.strip().lstrip("#").strip()
        if text and not text.startswith("<!--"):
            return text
    return ""


def _read(path):
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def _describe(path):
    text = _read(path)
    if text is None:
        return None
    fields, body = _split_frontmatter(text)
    description = " ".join((fields.get("description") or _first_text_line(body)).split())
    return fields, description[:DESCRIPTION_MAX]


# ---------------------------------------------------------------- onde procurar

def _home(home=None):
    return Path(home) if home is not None else Path.home()


def _ancestors(folder, home=None):
    """A pasta e todas as de cima, da mais perto para a mais longe. Com `home`, para ANTES dele
    quando a pasta está dentro dele (o `.claude` do home é o global, não um projeto)."""
    path = Path(folder)
    out = []
    home_real = os.path.normcase(os.path.realpath(home)) if home is not None else None
    for candidate in [path, *path.parents]:
        # compara o caminho de verdade: um caminho curto do Windows (ADMINI~1) também é o home
        if home_real is not None and (candidate == home or os.path.normcase(os.path.realpath(candidate)) == home_real):
            break
        out.append(candidate)
    return out


def claude_add_dirs(folder, home=None):
    """Pastas acima de `folder` com `.claude\\commands` ou `.claude\\skills` que o Claude Code NÃO
    acha sozinho: as que estão acima da raiz do repo git de `folder` (a busca dele para ali).
    Nunca inclui `~` (o `.claude` de lá é o global e já é carregado) nem `folder` em si."""
    if not folder:
        return []
    home_path = _home(home)
    git_root = None
    for candidate in _ancestors(folder, home_path):
        if (candidate / ".git").exists():
            git_root = candidate
            break
    if git_root is None:
        return []          # sem repo git por perto: a busca do Claude Code sobe até o topo sozinha
    found = []
    for candidate in _ancestors(git_root.parent, home_path) if git_root.parent != git_root else []:
        if candidate.parent == candidate:
            continue
        if (candidate / ".claude" / "commands").is_dir() or (candidate / ".claude" / "skills").is_dir():
            found.append(str(candidate))
    return found


def _commands_in(root, source, prefix=""):
    """[(nome, caminho, source)] dos `.md` de uma pasta `commands` (subpasta = `a:b:nome`)."""
    out = []
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*.md")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).with_suffix("")
        out.append((prefix + ":".join(rel.parts), path, source))
    return out


def _skills_in(root, source, prefix=""):
    out = []
    if not root.is_dir():
        return out
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return out
    for folder in entries:
        skill = folder / "SKILL.md"
        if skill.is_file():
            out.append((prefix + folder.name, skill, source))
    return out


def _plugin_entries(home):
    """Skills e comandos dos plugins instalados (`installed_plugins.json`), como `plugin:nome`."""
    raw = _read(home / ".claude" / "plugins" / "installed_plugins.json")
    try:
        plugins = (json.loads(raw) or {}).get("plugins", {}) if raw else {}
    except ValueError:
        return []
    out = []
    for key, installs in sorted(plugins.items()):
        name = str(key).split("@")[0]
        for install in installs if isinstance(installs, list) else []:
            base = install.get("installPath") if isinstance(install, dict) else None
            if not isinstance(base, str):
                continue
            base = Path(base)
            out += _skills_in(base / "skills", "global", name + ":")
            out += _commands_in(base / "commands", "global", name + ":")
    return out


def _candidates(folder, home):
    """Todas as skills, da mais prioritária para a menos (o 1º nome repetido vence)."""
    out = []
    if folder:
        for ancestor in _ancestors(folder, home):
            if ancestor.parent == ancestor:
                continue          # o `.claude` do home é o global; raiz do disco não tem projeto
            out += _commands_in(ancestor / ".claude" / "commands", "projeto")
            out += _skills_in(ancestor / ".claude" / "skills", "projeto")
    out += _skills_in(home / ".claude" / "skills", "global")
    out += _commands_in(home / ".claude" / "commands", "global")
    out += _plugin_entries(home)
    return out


def _scan(folder, home):
    seen, items = set(), []
    for name, path, source in _candidates(folder, home):
        if name in seen:
            continue
        info = _describe(path)
        if info is None:
            continue
        fields, description = info
        seen.add(name)
        items.append({"name": name, "description": description, "source": source, "_path": path})
    items.sort(key=lambda item: item["name"].lower())
    return items


def _entries(folder, home=None):
    key = (str(_home(home)), str(folder or ""))
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    items = _scan(Path(folder) if folder else None, _home(home))
    with _cache_lock:
        _cache[key] = (now, items)
    return items


def clear_cache():
    with _cache_lock:
        _cache.clear()


def list_skills(folder=None, home=None):
    """[{name, description, source}] ordenado por nome (`source`: "global" | "projeto")."""
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in _entries(folder, home)]


# ---------------------------------------------------------------- injeção para backends sem `/`

def find(name, folder=None, home=None):
    for item in _entries(folder, home):
        if item["name"] == name:
            return item
    return None


def expand(text, folder=None, home=None):
    """(texto novo, nome da skill) se `text` começa com `/nome` de uma skill que existe; senão
    (text, None). O corpo vai sem o frontmatter; `$ARGUMENTS` vira o resto da mensagem (e, se a
    skill não o usa, o resto entra no fim como "Pedido do usuário")."""
    match = _NAME_RE.match(text.strip()) if isinstance(text, str) else None
    if not match:
        return text, None
    item = find(match.group(1), folder, home)
    if item is None:
        return text, None
    raw = _read(item["_path"])
    if raw is None:
        return text, None
    _fields, body = _split_frontmatter(raw)
    body = body.strip()[:BODY_MAX]
    rest = (match.group(2) or "").strip()
    if "$ARGUMENTS" in body:
        body = body.replace("$ARGUMENTS", rest)
    elif rest:
        body = f"{body}\n\nPedido do usuário: {rest}"
    return f"Siga estas instruções (skill /{item['name']}):\n\n{body}", item["name"]
