"""`python -m cockpit doctor --setup`: lista ✔/✘ do que o cockpit precisa neste PC.

Somente leitura: não instala nada, não grava nada (instalar é o `setup.ps1`). Cada ✘ traz a ação.
Serve para um PC novo: `git clone` + `setup.ps1` + as chaves em `~\\.secrets`.

REGRA DESTE MÓDULO: não importa `ai_fallback` (nem nada que o importe, como `backends`) ao
carregar. É justamente quando `packages\\ai_fallback` falta que ele precisa rodar e dizer o ✘,
em vez de morrer com ImportError. O `__main__` despacha para cá ANTES dos imports pesados. O
`codex_exe()` da produção é carregado por caminho de arquivo, só quando o pacote existe.

Chave: só aparece "presente/ausente" e a origem (arquivo ou variável); nunca o valor.
"""
import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import fcc, janela, keys, memory_server, paths
from .config import ConfigError, load_config

REQUIRED_PYTHON = (3, 14)
FCC_VERSION = "6.19.3"           # o setup.ps1 instala esta versão (um teste confere as duas)
FCC_PACKAGE = "free-claude-code"
KEY_RULE = "a sua conta do provedor (nunca por Drive nem e-mail)"
WINDOWSAPPS = Path(r"C:\Program Files\WindowsApps")

OK, FAIL, OPTIONAL, INFO = "ok", "fail", "optional", "info"
_SYMBOL = {OK: "\u2714", FAIL: "\u2718", OPTIONAL: "\u25cb", INFO: "\u2139"}


class Check:
    """Uma linha da lista. `state`: ok | fail (obrigatório faltando) | optional | info."""

    def __init__(self, label, state, detail="", action=""):
        self.label = label
        self.state = state
        self.detail = detail
        self.action = action

    def as_tuple(self):
        return (self.label, self.state, self.detail, self.action)


# ---------------------------------------------------------------- Python / CLIs

def check_python(version=None):
    version = tuple(version or sys.version_info[:3])
    text = ".".join(str(part) for part in version)
    if tuple(version[:2]) == REQUIRED_PYTHON:
        return Check("Python 3.14", OK, text)
    return Check("Python 3.14", FAIL, f"encontrado {text}",
                 "instale o Python 3.14 (python.org) e rode o setup.ps1 de novo")


def check_claude(which=None):
    found = (which or shutil.which)("claude")
    if found:
        return Check("Claude Code (claude)", OK, found)
    return Check("Claude Code (claude)", FAIL, "não está no PATH",
                 "instale o Claude Code e rode `claude` uma vez para entrar na conta")


def _codex_exe_mirror(which=None, windowsapps=None):
    """Mesma ordem do `runtime.codex_exe()` da produção (usada só se o pacote não existe)."""
    which = which or shutil.which
    override = os.environ.get("AI_FALLBACK_CODEX_EXE", "").strip()
    if override:
        return override
    found = which("codex")
    if found:
        return found
    best = None
    try:
        for folder in Path(windowsapps or WINDOWSAPPS).glob("OpenAI.Codex_*"):
            match = re.match(r"OpenAI\.Codex_(\d+(?:\.\d+)*)_", folder.name)
            exe = folder / "app" / "resources" / "codex.exe"
            if match and exe.is_file():
                version = tuple(int(part) for part in match.group(1).split("."))
                if best is None or version > best[0]:
                    best = (version, exe)
    except OSError:
        pass
    return str(best[1]) if best else "codex"


def _codex_exe(package_dir, which=None):
    """`runtime.codex_exe()` do ai_fallback (carregado pelo arquivo, sob nome próprio, para não
    mexer em `sys.modules['ai_fallback']`); sem o pacote ou com falha, o espelho acima."""
    if package_dir is not None:
        try:
            spec = importlib.util.spec_from_file_location("_cockpit_setup_runtime",
                                                          Path(package_dir) / "runtime.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.codex_exe()
        except Exception:  # noqa: BLE001 - pacote velho/quebrado: o espelho responde igual
            pass
    return _codex_exe_mirror(which)


def check_codex(package_dir, which=None):
    exe = _codex_exe(package_dir, which)
    if Path(exe).is_file() or (which or shutil.which)(exe):
        return Check("Codex (codex)", OK, exe)
    return Check("Codex (codex)", FAIL, "não encontrado (PATH nem cópia da Microsoft Store)",
                 "instale o app Codex da Microsoft Store (ou `npm i -g @openai/codex`) e entre na conta")


# ---------------------------------------------------------------- Edge (janela própria)

def check_edge(find=None):
    """O cockpit abre numa janela própria (Edge --app, Story 8.5). Sem Edge ele cai no navegador
    padrão e avisa: por isso é opcional (○), não ✘."""
    exe = (find or janela.find_edge)()
    if exe:
        return Check("Microsoft Edge (janela própria)", OK, exe)
    return Check("Microsoft Edge (janela própria)", OPTIONAL,
                 "não encontrado: o cockpit abre no navegador padrão, sem a janela própria",
                 "instale o Microsoft Edge (vem com o Windows 10/11; winget install --id Microsoft.Edge -e) "
                 "e abra o cockpit de novo")


# ---------------------------------------------------------------- tkinter (diálogo de pasta)

def check_tkinter(probe=None):
    """O botão "escolher…" abre o diálogo de pasta do Windows pelo tkinter (Story 8.3). Sem ele o
    cockpit funciona: a pasta continua podendo ser digitada. Por isso é opcional (○), não ✘."""
    label = "tkinter (diálogo de pasta)"
    try:
        (probe or _probe_tkinter)()
    except Exception as exc:  # noqa: BLE001 - ImportError, TclError, ou o que o Python quebrado soltar
        return Check(label, OPTIONAL,
                     f"indisponível ({type(exc).__name__}): o botão \"escolher…\" não abre o diálogo; "
                     "dá para digitar o caminho",
                     "reinstale o Python 3.14 (python.org) marcando \"tcl/tk and IDLE\" em Optional Features, "
                     "ou rode `winget install --id Python.Python.3.14 -e`")
    return Check(label, OK, "disponível")


def _probe_tkinter():
    """Importa o tkinter e cria um interpretador Tcl (acha as bibliotecas tcl/tk sem abrir janela)."""
    import tkinter
    tkinter.Tcl().eval("info patchlevel")


# ---------------------------------------------------------------- ai_fallback

def check_ai_fallback(root):
    """(Check, pasta ou None). Falta = ✘; sem `chat_route` (cópia de antes de 10/11) = ✘."""
    try:
        folder = paths.find_ai_fallback(start=root)
    except paths.AiFallbackNotFound:
        return Check("packages\\ai_fallback", FAIL, "não encontrado ao lado do repositório",
                     paths.AI_FALLBACK_ACTION), None
    try:
        source = (folder / "chat.py").read_bytes().decode("utf-8", errors="replace")
    except OSError:
        source = ""
    if not re.search(r"^def chat_route\(", source, re.M):
        return Check("packages\\ai_fallback", FAIL, f"{folder} está velho (sem chat_route)",
                     paths.AI_FALLBACK_ACTION), folder
    return Check("packages\\ai_fallback", OK, str(folder)), folder


# ---------------------------------------------------------------- FCC / uv

def find_uv(which=None):
    found = (which or shutil.which)("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    return str(candidate) if candidate.is_file() else None


def _version_line(argv, run=None):
    try:
        done = (run or subprocess.run)([*argv, "--version"], capture_output=True, text=True, timeout=20,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = (done.stdout or "").strip().splitlines()
    return lines[0].strip() if done.returncode == 0 and lines else ""


def check_fcc(which=None, run=None):
    argv = fcc.executable()
    if argv:
        return Check("free-claude-code (fcc-server)", OK,
                     _version_line(argv, run) or argv[0])
    if find_uv(which):
        action = ("rode o setup.ps1: instala com `uv tool install --python 3.14 "
                  f"{FCC_PACKAGE}=={FCC_VERSION}` (não roda o instalador oficial)")
    else:
        action = ("instale o uv (https://docs.astral.sh/uv/) e rode o setup.ps1 de novo; o setup "
                  f"instala o FCC com `uv tool install {FCC_PACKAGE}=={FCC_VERSION}`")
    return Check("free-claude-code (fcc-server)", FAIL, "fcc-server não encontrado", action)


# ---------------------------------------------------------------- ai-memory

def _read_text(path):
    try:
        return Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""


def check_memory(config):
    """[Check do servidor, Check informativo dos hooks]."""
    settings = memory_server.Settings.from_config(config)
    enabled = bool((config.get("memory") or {}).get("enabled", True))
    state_missing = FAIL if enabled else OPTIONAL
    data = memory_server.data_dir()
    problems = []
    if not Path(settings.exe).is_file():
        problems.append(f"falta {settings.exe}")
    if not (data / "config.toml").is_file():
        problems.append(f"falta {data / 'config.toml'}")
    if memory_server.token() is None:
        problems.append("falta o token de acesso")
    if problems:
        out = [Check("ai-memory (memória)", state_missing, "; ".join(problems),
                     "rode o setup.ps1 (instala pelo scripts\\instalar-ai-memory.ps1, "
                     "sem `ai-memory setup`)")]
    else:
        out = [Check("ai-memory (memória)", OK, _version_line([settings.exe]) or settings.exe)]
    home = Path.home()
    seen = [name for name, path in (("Claude Code", home / ".claude" / "settings.json"),
                                    ("Codex", home / ".codex" / "hooks.json"))
            if "ai-memory" in _read_text(path)]
    if seen:
        out.append(Check("Hooks do ai-memory nos CLIs", INFO, "instalados: " + ", ".join(seen)))
    else:
        out.append(Check("Hooks do ai-memory nos CLIs", INFO,
                         "não instalados neste PC (o setup não os instala; opcional)",
                         f'para gravar as sessões (um comando por agente): "{settings.exe}" '
                         "install-hooks --agent claude-code --apply --capture-mode allowlist  e  "
                         "install-hooks --agent codex --apply --capture-mode allowlist "
                         "(README, seção Memória)"))
    return out


# ---------------------------------------------------------------- chaves

def key_specs(config):
    """[{path, id, file, consumers, required}] dedupe por arquivo; ordem: backends, ai-memory."""
    specs = {}

    def add(key_id, key_file, consumer, required):
        path = keys.key_path(key_id, key_file)
        entry = specs.setdefault(str(path), {"path": path, "id": key_id, "file": key_file,
                                             "consumers": [], "required": False})
        if consumer not in entry["consumers"]:
            entry["consumers"].append(consumer)
        entry["required"] = entry["required"] or required

    backends = config.get("backends") or {}
    ordered = list(config.get("order") or []) + [b for b in backends if b not in (config.get("order") or [])]
    for bid in ordered:
        cfg = backends.get(bid) or {}
        required = bool(cfg.get("enabled", True)) and not cfg.get("paid", False)
        if cfg.get("key_file"):
            add(bid, cfg["key_file"], bid, required)
        if cfg.get("fcc_key_file"):
            add(cfg.get("fcc_key_id") or fcc.DEFAULT_KEY_ID, cfg["fcc_key_file"], bid, required)
    memory_on = bool((config.get("memory") or {}).get("enabled", True))
    add(memory_server.LLM_KEY_ID, None, "ai-memory (resumo)", memory_on)
    add(memory_server.FALLBACK_KEY_ID, None, "ai-memory (fallback do resumo)", False)
    return list(specs.values())


def check_keys(config):
    out = []
    for spec in key_specs(config):
        status = keys.key_status(spec["id"], spec["file"])
        name = spec["path"].name
        used = "usada por " + ", ".join(spec["consumers"])
        if status["configured"]:
            origin = "arquivo" if status["source"] == "file" else f"variável {keys.env_var_name(spec['id'])}"
            out.append(Check(f"Chave {name}", OK, f"presente ({origin}); {used}"))
        elif spec["required"]:
            out.append(Check(f"Chave {name}", FAIL, f"ausente; {used}",
                             f"grave a chave de {KEY_RULE} em {spec['path']}"))
        else:
            out.append(Check(f"Chave {name}", OPTIONAL, f"ausente (opcional); {used}",
                             f"se for usar, grave a chave de {KEY_RULE} em {spec['path']}"))
    return out


def key_list(config):
    """Nomes dos arquivos de `~\\.secrets` que este PC precisa (obrigatórios primeiro)."""
    specs = key_specs(config)
    return ([s["path"].name for s in specs if s["required"]],
            [s["path"].name for s in specs if not s["required"]])


# ---------------------------------------------------------------- tudo

def run_checks(root=None, config=None, which=None, run=None, version=None):
    """Lista de Check na ordem de exibição."""
    root = Path(root) if root is not None else paths.project_root()
    checks = [check_python(version), check_claude(which)]
    fallback_check, package_dir = check_ai_fallback(root)
    checks.append(check_codex(package_dir, which))
    checks.append(check_edge())
    checks.append(check_tkinter())
    checks.append(fallback_check)
    checks.append(check_fcc(which, run))
    if config is None:
        try:
            config = load_config()
        except ConfigError as exc:
            checks.append(Check("Configuração (config\\backends.json)", FAIL, str(exc),
                                "corrija o arquivo citado (ou apague o config\\local.json quebrado)"))
            return checks
    checks.append(Check("Configuração (config\\backends.json)", OK, "lida"))
    checks.extend(check_memory(config))
    checks.extend(check_keys(config))
    return checks


def format_checklist(checks, config=None):
    lines = ["AI Cockpit \u2014 conferência deste PC", ""]
    for check in checks:
        head = f"  {_SYMBOL[check.state]} {check.label}"
        lines.append(head + (f" \u2014 {check.detail}" if check.detail else ""))
        if check.action:
            lines.append(f"      \u2192 {check.action}")
    if config is not None:
        required, optional = key_list(config)
        lines += ["", "Chaves esperadas em ~\\.secrets\\: "
                  + (", ".join(required) or "nenhuma"),
                  "  opcionais (rotas pagas, desligadas por padrão): " + (", ".join(optional) or "nenhuma")]
    failed = [c for c in checks if c.state == FAIL]
    lines.append("")
    if failed:
        lines.append(f"Resultado: {len(failed)} item(ns) obrigatório(s) faltando (\u2718). "
                     "Faça a ação de cada um e rode de novo.")
    else:
        lines.append("Resultado: tudo o que é obrigatório está no lugar.")
    return "\n".join(lines)


def main(argv=None):
    """Imprime a lista; 0 se nenhum ✘, 1 se falta algo obrigatório, 2 se o uso estiver errado."""
    parser = argparse.ArgumentParser(prog="python -m cockpit doctor",
                                     description="conferência do PC: lista \u2714/\u2718 com a ação")
    parser.add_argument("--setup", action="store_true", required=True)
    parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    config = None
    try:
        config = load_config()
    except ConfigError:
        pass  # run_checks mostra o ✘ da configuração
    checks = run_checks(config=config)
    print(format_checklist(checks, config))
    return 1 if any(c.state == FAIL for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main(["--setup", *sys.argv[1:]]))
