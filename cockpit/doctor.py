"""Diagnóstico dos backends: `status()` e `probe()` (1 chamada real mínima)."""
import json
import re
import urllib.error
import urllib.request

from . import backends as backends_mod
from . import keys
from .config import load_config

PROBE_PROMPT = "Reply with exactly OK."
PROBE_MAX_OUTPUT = 512  # modelos de raciocínio gastam token pensando; 512 sobra para um "OK"
PROBE_EFFORT = "low"
MODELS_URL = "https://openrouter.ai/api/v1/models"
_REASON_TEXT = {
    "request_too_large": "pedido maior que o limite do provedor",
    "chat_daily_budget": "teto diário do app esgotado",
    "chat_key_missing": "sem chave",
    "chat_key_invalid": "chave inválida",
    "anthropic_key_invalid": "chave inválida",
}


def status(config=None):
    """{id: {enabled, paid, model, key: {configured, source}, available: [ok, motivo]}}."""
    config = config or load_config()
    out = {}
    for bid, backend in backends_mod.load_backends(config).items():
        ok, reason = backend.available()
        out[bid] = {"enabled": backend.enabled, "paid": backend.paid, "model": backend.model,
                    "key": (backend.key_status() if hasattr(backend, "key_status")
                            else keys.describe_key(bid, backend.cfg)),
                    "available": [ok, reason]}
    return out


def _list_models(timeout=30):
    req = urllib.request.Request(MODELS_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return [m["id"] for m in json.load(response).get("data", []) if isinstance(m.get("id"), str)]


def _check_openrouter_model(model):
    """None se o modelo está no /models; senão a mensagem de FAIL com até 5 `:free`."""
    try:
        ids = _list_models()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"FAIL não consegui ler o /models do OpenRouter ({type(exc).__name__})"
    if model in ids:
        return None
    free = [i for i in ids if i.endswith(":free")][:5]
    return (f"FAIL modelo saiu do /models: {model}; :free atuais: "
            + (", ".join(free) if free else "nenhum"))


def _is_ok(text):
    return re.fullmatch(r"ok\.?", "".join(text.split()), re.I) is not None


def probe(backend_id, config=None):
    """(ok, mensagem). Uma chamada real mínima; nunca mostra chave nem corpo cru."""
    config = config or load_config()
    backend_map = backends_mod.load_backends(config)
    if backend_id not in backend_map:
        return False, f"FAIL backend desconhecido: {backend_id}"
    backend = backend_map[backend_id]
    if not backend.enabled:
        return False, "SKIP desligado"
    if hasattr(backend, "probe"):  # CLI (login) e FCC (proxy local) não têm chave: o backend faz a própria chamada
        return backend.probe()
    if not keys.describe_key(backend_id, backend.cfg)["configured"]:
        return False, "SKIP sem chave"
    if backend_id == "openrouter":
        problem = _check_openrouter_model(backend.model)
        if problem:
            return False, problem
    history = [{"role": "user", "content": PROBE_PROMPT}]
    kwargs = {"model": backend.model, "system": None,
              "key": keys.read_key(backend_id, backend.cfg.get("key_file")),
              "max_output_tokens": PROBE_MAX_OUTPUT}
    kwargs.update(backend._route_kwargs())
    if backend_id == "api":
        kwargs["effort"] = PROBE_EFFORT
    try:
        result = backends_mod.layer.chat_route(backend_id, history, **kwargs)
    except backends_mod.Unavailable as exc:
        reason = str(exc)
        return False, f"FAIL indisponível: {_REASON_TEXT.get(reason, reason)}"
    except RuntimeError as exc:
        return False, f"FAIL configuração: {keys.mask_secrets(str(exc))}"
    except ValueError as exc:
        return False, f"FAIL argumento: {keys.mask_secrets(str(exc))}"
    if not _is_ok(result["text"]):
        return False, f"FAIL resposta inesperada ({len(result['text'])} caracteres)"
    usage = result["usage"]
    return True, (f"PASS modelo={result['model']} "
                  f"tokens={usage.get('input_tokens')}+{usage.get('output_tokens')}")
