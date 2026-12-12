"""Leitor de chaves de API.

Regra (igual à da produção): o ARQUIVO vence a variável de ambiente.
  1. `key_file` do backend (com `~` expandido), senão `~/.secrets/<id>.key`;
  2. se o arquivo não existe, está vazio ou é inválido: variável `<ID>_API_KEY`
     (`api` = OPENAI_API_KEY, `anthropic` = ANTHROPIC_API_KEY).

`read_key` é a única função que devolve a chave, e só para quem vai chamar o
provedor. `key_status` e `describe_key` dizem apenas {configured, source}.
Nenhuma exceção ou mensagem deste módulo contém a chave.
"""
import os
import threading
from pathlib import Path

_ENV_NAMES = {"api": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
_MIN_MASK_LEN = 8

_known = set()
_known_lock = threading.Lock()


def env_var_name(backend_id: str) -> str:
    return _ENV_NAMES.get(backend_id, backend_id.upper().replace("-", "_") + "_API_KEY")


def key_path(backend_id: str, key_file=None) -> Path:
    """Caminho do arquivo da chave (`~` expandido)."""
    if key_file:
        return Path(str(key_file)).expanduser()
    return Path("~").expanduser() / ".secrets" / (backend_id + ".key")


def _clean(raw):
    """Chave limpa, ou None se vazia ou com espaço interno."""
    if raw is None:
        return None
    key = raw.strip()
    if not key or any(ch.isspace() for ch in key):
        return None
    return key


def _from_file(path: Path):
    try:
        raw = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    return _clean(raw)


def _resolve(backend_id: str, key_file=None):
    """(chave, origem) ou (None, None)."""
    key = _from_file(key_path(backend_id, key_file))
    if key:
        return key, "file"
    key = _clean(os.environ.get(env_var_name(backend_id)))
    if key:
        return key, "env"
    return None, None


def read_key(backend_id: str, key_file=None):
    """Devolve a chave ou None. Só para quem vai chamar o provedor."""
    key, _source = _resolve(backend_id, key_file)
    if key and len(key) >= _MIN_MASK_LEN:
        with _known_lock:
            _known.add(key)
    return key


def key_status(backend_id: str, key_file=None) -> dict:
    """{configured: bool, source: "file"|"env"|None}; nunca a chave."""
    key, source = _resolve(backend_id, key_file)
    return {"configured": key is not None, "source": source}


def describe_key(backend_id: str, backend_cfg=None) -> dict:
    """Mesmo que key_status, lendo o `key_file` da config do backend."""
    key_file = (backend_cfg or {}).get("key_file")
    return key_status(backend_id, key_file)


def register_secret(value: str) -> None:
    """Marca um valor para ser mascarado nos logs."""
    if value and len(value) >= _MIN_MASK_LEN:
        with _known_lock:
            _known.add(value)


def known_secrets() -> list:
    """Chaves já lidas/registradas (uso interno do mascaramento do log)."""
    with _known_lock:
        return sorted(_known, key=len, reverse=True)


def mask_secrets(text: str) -> str:
    """Troca qualquer chave conhecida presente em `text` por ***."""
    if not text:
        return text
    for secret in known_secrets():
        if secret in text:
            text = text.replace(secret, "***")
    return text
