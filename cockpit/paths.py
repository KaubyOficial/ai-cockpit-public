"""Pastas do AI Cockpit e localização do pacote compartilhado ai_fallback."""
import os
from pathlib import Path

# Ação única para "ausente" e "velho" (o doctor --setup e o erro do import citam este texto).
# A pasta packages\ai_fallback faz parte do repositório; faltando ou velha, restaura-se do git.
AI_FALLBACK_ACTION = (
    "restaure a pasta packages\\ai_fallback do repositório (`git checkout -- packages/ai_fallback`, "
    "ou clone o repositório de novo); ela vem junto do código e não é instalada à parte"
)
AI_FALLBACK_MISSING = "packages\\ai_fallback não encontrado; " + AI_FALLBACK_ACTION


class AiFallbackNotFound(RuntimeError):
    """packages/ai_fallback/runtime.py não existe em nenhuma pasta acima (nem na raiz do repo)."""


def project_root() -> Path:
    """Raiz do repo ai-cockpit (pai do pacote `cockpit`)."""
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    """`config/` do projeto, ou a pasta de COCKPIT_CONFIG_DIR (usada pelos testes)."""
    override = os.environ.get("COCKPIT_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return project_root() / "config"


def data_dir() -> Path:
    """`data/` do projeto, ou a pasta de COCKPIT_DATA_DIR (usada pelos testes)."""
    override = os.environ.get("COCKPIT_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return project_root() / "data"


def logs_dir() -> Path:
    return data_dir() / "logs"


def chats_dir() -> Path:
    return data_dir() / "chats"


def ensure_dirs() -> None:
    """Cria data/, data/logs e data/chats se faltarem."""
    for folder in (data_dir(), logs_dir(), chats_dir()):
        folder.mkdir(parents=True, exist_ok=True)


def find_ai_fallback(start=None) -> Path:
    """Sobe as pastas a partir de `start` (padrão: este arquivo) até achar
    `packages/ai_fallback/runtime.py`; devolve a pasta `packages/ai_fallback`."""
    here = Path(start).resolve() if start is not None else Path(__file__).resolve()
    for folder in (here, *here.parents):
        candidate = folder / "packages" / "ai_fallback"
        if (candidate / "runtime.py").is_file():
            return candidate
    raise AiFallbackNotFound(AI_FALLBACK_MISSING)
