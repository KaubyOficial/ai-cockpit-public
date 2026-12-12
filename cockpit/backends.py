"""Backends HTTP do AI Cockpit (Story 1.3).

Interface única: `Backend.available() -> (ok, motivo)` e
`Backend.send(chat, text) -> iterador de eventos`:

    {"type": "delta", "text": ...}
    {"type": "done", "text": <texto todo>, "model": ..., "usage": {...}, "backend": <id>}

A camada `ai_fallback.chat` não tem streaming: o backend HTTP emite 1 `delta` com
o texto inteiro e depois `done`. Falha = exceção da camada (`Unavailable` com o
motivo em `str(exc)`, ou `RuntimeError` de configuração) sem engolir; quem decide
trocar de backend é a cadeia (Story 1.5). `send` é um gerador: nada acontece (nem
a recusa por tamanho) até iterar. Não altera o dict `chat` e não grava a conversa.
A chave só passa de `keys.read_key` para `chat_route`: nunca vai a log, evento ou
motivo.
"""
import copy
import math
import sys
import time

from . import fcc, keys, paths
from .logsetup import get_logger

_PACKAGES = str(paths.find_ai_fallback().parent)
if _PACKAGES not in sys.path:
    sys.path.insert(0, _PACKAGES)

from ai_fallback import chat as layer  # noqa: E402
from ai_fallback import runtime  # noqa: E402

Unavailable = runtime.Unavailable

log = get_logger("backends")

REQUEST_TOO_LARGE = "request_too_large"
FCC_DOWN = "fcc_desligado"  # o proxy local não responde: o estado já aparece em `available()`
# Motivos de `available()` (a tela mostra tal e qual).
REASON_DISABLED = "desligado"
REASON_NO_KEY = "sem chave"
# Estimativa do pedido (sem tokenizador, só stdlib): ceil(caracteres / 3) é folgada
# para texto em português/alemão; soma-se o teto de saída e 256 de margem de formato.
CHARS_PER_TOKEN = 3
REQUEST_MARGIN_TOKENS = 256
DEFAULT_COMPAT_MAX_OUTPUT = 4096  # o mesmo padrão que a camada usa quando não há teto


def history_of(chat, text):
    """[{role, content}] de `chat["messages"]` + a nova mensagem do usuário. Cópia nova."""
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in (chat or {}).get("messages", [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
    ]
    history.append({"role": "user", "content": text})
    return history


def is_per_request(exc, backend_id=None):
    """True se a falha é só deste pedido (não pausa a rota): o que a camada diz
    mais `request_too_large` (recusa local por tamanho) e `fcc_desligado` (o FCC fora do ar
    é lido ao vivo por `available()`; pausar 5 min seguraria a rota depois de ele voltar)."""
    if isinstance(exc, Unavailable) and str(exc) in (REQUEST_TOO_LARGE, FCC_DOWN):
        return True
    return layer.is_per_request(exc, backend_id)


def _hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


class Backend:
    """Backend HTTP genérico; as subclasses fixam o provedor e os argumentos extras."""

    kind = "http"

    def __init__(self, backend_id, cfg):
        self.id = backend_id
        self.cfg = dict(cfg or {})

    @property
    def enabled(self):
        return bool(self.cfg.get("enabled", True))

    @property
    def paid(self):
        return bool(self.cfg.get("paid", False))

    @property
    def model(self):
        return self.cfg.get("model")

    @property
    def tools(self):
        """Edita arquivos e roda comandos? HTTP: só com `tools: true` na config (Story 9.6; medido no
        spike 9.6, nvidia/openrouter com nemotron-3-ultra geram lixo e ficam `false`); CLI: tem agente próprio."""
        value = self.cfg.get("tools")
        return value if isinstance(value, bool) else self.kind == "cli"

    def with_model(self, model, effort=None):
        """Cópia deste backend com OUTRO modelo (e esforço) só para este pedido (nível do chat, Épico 10):
        a config do ⚙ não muda e o objeto original fica intacto. Sem `effort`, o modelo usa o esforço
        dele (a chave `reasoning_effort` do ⚙ sai, como na medição da 10.1)."""
        clone = copy.copy(self)
        cfg = dict(self.cfg)
        cfg["model"] = model
        if effort:
            cfg["reasoning_effort"] = effort
        else:
            cfg.pop("reasoning_effort", None)
        clone.cfg = cfg
        return clone

    @property
    def cooldown_id(self):
        """Linha da tabela de pausa (compartilhada com a produção) deste backend."""
        return self.id

    def usable_for(self, chat):
        """(ok, motivo): o backend serve a ESTE chat? Os HTTP servem a qualquer um;
        os de CLI exigem pasta de projeto."""
        return True, ""

    def available(self):
        """(ok, motivo). Nunca levanta; motivo vazio quando ok."""
        if not self.enabled:
            return False, REASON_DISABLED
        try:
            if not keys.describe_key(self.id, self.cfg)["configured"]:
                return False, REASON_NO_KEY
            until = layer.cooldown_until(self.id)
        except Exception:  # estado da camada ilegível não pode derrubar a tela
            return False, "estado da camada ilegível"
        if until:
            return False, f"em pausa até {_hhmm(until)}"
        return True, ""

    def _route_kwargs(self):
        """Argumentos extras de chat_route (base_url, tetos diários, effort)."""
        return {}

    def _max_output(self):
        return self.cfg.get("max_output_tokens")

    def estimate_request_tokens(self, history, system=None):
        chars = len(system or "") + sum(len(m["content"]) for m in history)
        output = self._max_output() or DEFAULT_COMPAT_MAX_OUTPUT
        return math.ceil(chars / CHARS_PER_TOKEN) + output + REQUEST_MARGIN_TOKENS

    def check_size(self, history, system=None):
        """Recusa local, antes da rede, se o pedido passa de `max_request_tokens`."""
        limit = self.cfg.get("max_request_tokens")
        if limit and self.estimate_request_tokens(history, system) > limit:
            raise Unavailable(REQUEST_TOO_LARGE)

    def request(self, chat, text, system=None):
        """(messages, kwargs) que `send` entrega a `chat_route`; sem rede, sem tocar `chat`."""
        history = history_of(chat, text)
        kwargs = {"model": self.model, "system": system,
                  "key": keys.read_key(self.id, self.cfg.get("key_file")),
                  "max_output_tokens": self._max_output()}
        kwargs.update(self._route_kwargs())
        return history, kwargs

    def send(self, chat, text, system=None, agent=None):
        """`agent` (um `agent_tools.Session`) liga o laço de ferramentas (Story 9.6); sem ele, é o
        chat simples de sempre."""
        if agent is not None:
            from . import agent_tools  # import tardio: agent_tools importa este módulo
            yield from agent_tools.run_loop(self, chat, text, system, agent)
            return
        history, kwargs = self.request(chat, text, system)
        self.check_size(history, system)
        result = layer.chat_route(self.id, history, **kwargs)
        yield {"type": "delta", "text": result["text"]}
        yield {"type": "done", "text": result["text"], "model": result["model"],
               "usage": result["usage"], "backend": self.id}


class AnthropicBackend(Backend):
    """Claude API (Messages API), pago."""


class OpenAIBackend(Backend):
    """OpenAI Responses API (backend `api`), pago; o teto pago da produção vale."""

    def _route_kwargs(self):
        effort = self.cfg.get("reasoning_effort")   # só quando o chat escolheu um nível com esforço
        return {"effort": effort} if effort else {}


class OpenAICompatBackend(Backend):
    """Gemini, Groq, OpenRouter e NIM: `{base_url}/chat/completions`."""

    def _route_kwargs(self):
        kwargs = {}
        for field in ("base_url", "daily_tokens", "daily_requests"):
            if self.cfg.get(field):
                kwargs[field] = self.cfg[field]
        return kwargs


class FccChatBackend(OpenAICompatBackend):
    """Chat simples (sem agente) pelo `/v1/chat/completions` do FCC (Story 2.3). Medido no
    spike 0.3 (seção 10): NVIDIA NIM responde 200 sem stream; com Groq o FCC 6.19.3 dá 500
    sem stream, por isso o provedor por trás é o NIM. O proxy local não pede chave (o modelo
    por trás é o que o `fcc start` configurou); o modelo raciocina antes de responder,
    então o teto de saída precisa de folga e o prazo é generoso (NIM passou de 2 min)."""

    DEFAULT_TIMEOUT = 600
    LOCAL_KEY = fcc.LOCAL_TOKEN

    def available(self):
        """(ok, motivo). Nunca levanta; `FCC desligado` quando o proxy não responde."""
        if not self.enabled:
            return False, REASON_DISABLED
        try:
            if not fcc.healthy(self.cfg.get("base_url")):
                return False, fcc.REASON_DOWN
            until = layer.cooldown_until(self.cooldown_id)
        except Exception:  # estado da camada ilegível não pode derrubar a tela
            return False, "estado da camada ilegível"
        if until:
            return False, f"em pausa até {_hhmm(until)}"
        return True, ""

    def key_status(self):
        return {"configured": True, "source": "FCC local (sem chave)"}

    def _route_kwargs(self):
        kwargs = super()._route_kwargs()
        kwargs["timeout"] = self.cfg.get("timeout_seconds") or self.DEFAULT_TIMEOUT
        return kwargs

    def request(self, chat, text, system=None):
        history, kwargs = super().request(chat, text, system)
        kwargs["key"] = self.LOCAL_KEY
        return history, kwargs

    def send(self, chat, text, system=None, agent=None):
        if not fcc.healthy(self.cfg.get("base_url")):
            raise Unavailable(FCC_DOWN)
        try:
            yield from super().send(chat, text, system, agent)
        except Unavailable as exc:
            # a conexão caiu no meio: se o FCC sumiu, o motivo é ele, não o provedor
            if str(exc) == "chat_network" and not fcc.healthy(self.cfg.get("base_url")):
                raise Unavailable(FCC_DOWN) from None
            raise

    def probe(self):
        """(ok, mensagem) do `doctor --probe`: 1 chamada real mínima."""
        ok, reason = self.available()
        if not ok:
            return False, f"SKIP {reason}"
        history = [{"role": "user", "content": "Reply with exactly OK."}]
        kwargs = {"model": self.model, "system": None, "key": self.LOCAL_KEY,
                  "max_output_tokens": self._max_output() or 512}
        kwargs.update(self._route_kwargs())
        try:
            result = layer.chat_route(self.id, history, **kwargs)
        except Unavailable as exc:
            return False, f"FAIL indisponível: {exc}"
        except (RuntimeError, ValueError) as exc:
            return False, f"FAIL {type(exc).__name__}: {keys.mask_secrets(str(exc))[:300]}"
        if "".join(result["text"].split()).rstrip(".").lower() != "ok":
            return False, f"FAIL resposta inesperada ({len(result['text'])} caracteres)"
        usage = result["usage"]
        return True, (f"PASS modelo={result['model']} "
                      f"tokens={usage.get('input_tokens')}+{usage.get('output_tokens')}")


_CLASSES = {"anthropic": AnthropicBackend, "api": OpenAIBackend, "fcc": FccChatBackend}


def make_backend(backend_id, cfg):
    """Backend para `backend_id`: HTTP, ou de CLI (`kind: "cli"`, ver `cli_backends`).
    ValueError se o `kind` for outro ou o id de CLI não tiver implementação."""
    kind = (cfg or {}).get("kind", "http")
    if kind == "cli":
        from . import cli_backends  # import tardio: cli_backends importa este módulo
        return cli_backends.make(backend_id, cfg)
    if kind != "http":
        raise ValueError(f"backend '{backend_id}' tem kind desconhecido: {kind}")
    return _CLASSES.get(backend_id, OpenAICompatBackend)(backend_id, cfg)


def load_backends(config):
    """{id: Backend} dos backends da config efetiva. Id `cli` sem implementação ainda
    (ex.: Codex antes da Story 2.2) é pulado com aviso no log, não derruba o app."""
    loaded = {}
    for bid, cfg in config["backends"].items():
        try:
            loaded[bid] = make_backend(bid, cfg)
        except ValueError:
            if cfg.get("kind", "http") != "cli":
                raise
            log.warning("backend cli '%s' sem implementação; ignorado", bid)
    return loaded
