"""Config efetiva = config/backends.json (padrão, no git) + config/local.json
(ajuste local, fora do git).

Mescla profunda por backend e pelo bloco `memory`; o `order` do local substitui o do padrão inteiro;
`local.json` ausente = só o padrão. Arquivo com JSON inválido ou formato errado
dá ConfigError citando o arquivo.
"""
import copy
import json
from pathlib import Path

from . import paths

KINDS = ("http", "cli")
_BOOL_FIELDS = ("enabled", "paid")
_INT_FIELDS = ("daily_tokens", "daily_requests", "max_request_tokens", "max_output_tokens",
               "timeout_seconds")
_STR_FIELDS = ("model", "base_url", "key_file")
# Bloco "memory" (ai-memory, épico 4): campo -> (tipo, mínimo)
MEMORY_BOOL = ("enabled",)
MEMORY_STR = ("base_url", "exe", "workspace")
MEMORY_INT = {"max_context_chars": 500, "record_every_n": 1}
# Teto de chats abertos ao mesmo tempo na tela (épico 5): 3 à vista + 2 em aba por padrão.
DEFAULT_MAX_OPEN_CHATS = 5
MAX_OPEN_CHATS_RANGE = (1, 20)


class ConfigError(ValueError):
    """Config ilegível ou inválida; a mensagem diz qual arquivo."""


def _load_json(path: Path):
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"{path}: não foi possível ler ({exc.strerror or exc})") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: não é UTF-8 válido") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: JSON inválido (linha {exc.lineno}, coluna {exc.colno}: {exc.msg})") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a raiz deve ser um objeto JSON")
    return data


def _check_memory(block, path: Path) -> None:
    if block is None:
        return
    if not isinstance(block, dict):
        raise ConfigError(f"{path}: 'memory' deve ser um objeto")
    for field, value in block.items():
        if field in MEMORY_BOOL:
            if not isinstance(value, bool):
                raise ConfigError(f"{path}: memory: '{field}' deve ser true/false")
        elif field in MEMORY_STR:
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{path}: memory: '{field}' deve ser texto não vazio")
        elif field in MEMORY_INT:
            if isinstance(value, bool) or not isinstance(value, int) or value < MEMORY_INT[field]:
                raise ConfigError(f"{path}: memory: '{field}' deve ser inteiro >= {MEMORY_INT[field]}")
        # campo desconhecido é ignorado: outras etapas do épico 4 podem acrescentar chaves ao bloco


def _check_shape(data: dict, path: Path, partial: bool) -> None:
    if "handoff_max_chars" in data:
        value = data["handoff_max_chars"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1000:
            raise ConfigError(f"{path}: 'handoff_max_chars' deve ser inteiro >= 1000")
    if "max_open_chats" in data:
        value = data["max_open_chats"]
        if (isinstance(value, bool) or not isinstance(value, int)
                or not MAX_OPEN_CHATS_RANGE[0] <= value <= MAX_OPEN_CHATS_RANGE[1]):
            raise ConfigError(f"{path}: 'max_open_chats' deve ser inteiro de "
                              f"{MAX_OPEN_CHATS_RANGE[0]} a {MAX_OPEN_CHATS_RANGE[1]}")
    _check_memory(data.get("memory"), path)
    order = data.get("order")
    if order is not None and (not isinstance(order, list) or not all(isinstance(x, str) for x in order)):
        raise ConfigError(f"{path}: 'order' deve ser uma lista de ids")
    if not partial and order is None:
        raise ConfigError(f"{path}: falta 'order'")
    backends = data.get("backends")
    if backends is None:
        if not partial:
            raise ConfigError(f"{path}: falta 'backends'")
        return
    if not isinstance(backends, dict):
        raise ConfigError(f"{path}: 'backends' deve ser um objeto")
    for bid, cfg in backends.items():
        if not isinstance(cfg, dict):
            raise ConfigError(f"{path}: backend '{bid}' deve ser um objeto")
        for field in _BOOL_FIELDS:
            if field in cfg and not isinstance(cfg[field], bool):
                raise ConfigError(f"{path}: backend '{bid}': '{field}' deve ser true/false")
        for field in _INT_FIELDS:
            if field in cfg and (isinstance(cfg[field], bool) or not isinstance(cfg[field], int) or cfg[field] < 0):
                raise ConfigError(f"{path}: backend '{bid}': '{field}' deve ser inteiro >= 0")
        for field in _STR_FIELDS:
            if field in cfg and not isinstance(cfg[field], str):
                raise ConfigError(f"{path}: backend '{bid}': '{field}' deve ser texto")
        if "kind" in cfg and cfg["kind"] not in KINDS:
            raise ConfigError(f"{path}: backend '{bid}': 'kind' deve ser 'http' ou 'cli'")


def merge_config(default: dict, local: dict) -> dict:
    """Devolve uma cópia de `default` com `local` aplicado."""
    result = copy.deepcopy(default)
    for key, value in local.items():
        if key == "backends":
            for bid, cfg in value.items():
                merged = result["backends"].setdefault(bid, {})
                merged.update(copy.deepcopy(cfg))
        elif key == "order":
            result["order"] = list(value)
        elif key == "memory" and isinstance(result.get("memory"), dict):
            result["memory"].update(copy.deepcopy(value))
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_config(config_dir=None) -> dict:
    """Config efetiva. `config_dir` padrão = <repo>/config."""
    folder = Path(config_dir) if config_dir is not None else paths.config_dir()
    default_path = folder / "backends.json"
    local_path = folder / "local.json"
    default = _load_json(default_path)
    _check_shape(default, default_path, partial=False)
    effective = default
    if local_path.is_file():
        local = _load_json(local_path)
        _check_shape(local, local_path, partial=True)
        effective = merge_config(default, local)
    unknown = [bid for bid in effective["order"] if bid not in effective["backends"]]
    if unknown:
        source = local_path if local_path.is_file() else default_path
        raise ConfigError(f"{source}: 'order' cita backend inexistente: {', '.join(unknown)}")
    effective.setdefault("max_open_chats", DEFAULT_MAX_OPEN_CHATS)
    return effective
