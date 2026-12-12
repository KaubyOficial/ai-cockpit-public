"""Servidor local do AI Cockpit (Story 1.6): HTTP + SSE em 127.0.0.1:5297.

Rotas (EPIC-01 §5, mais as que a tela vai precisar):

    GET    /api/backends             estado de cada backend (nunca a chave)
    GET    /api/models               os 4 níveis de modelo de cada backend com a medição da 10.1:
                                     {backend: [{tier, model, effort, label, ok, why, permanent, checked_at, selectable}]}
    GET    /api/status[?paid=1][&refresh=claude]  saldo de cada backend: {backends: [...], read_at};
                                     leitura do Claude com mais de 15 min dispara `claude -p "/usage"` em
                                     segundo plano (claude_code: reading/read_label/error/raw); refresh=claude
                                     = pedido do usuário (◔ aberto, /usage digitado): ignora o recuo pós-falha
    GET    /api/chats                lista de resumos
    POST   /api/chats                {backend, model?, pane?, project_dir?, mode?, paid?}
    GET    /api/chats/<id>           o chat inteiro
    PATCH  /api/chats/<id>           backend, model, paid, title, mode, pane, project_dir, mcp, tier, effort
    DELETE /api/chats/<id>
    POST   /api/chats/<id>/messages  {text} -> SSE: delta, reset, fallback, memory, done, error
    GET    /api/memory               ai-memory: {enabled, state: on|off, label, reason}
    POST   /api/chats/<id>/memory/close  grava o que falta na memória e fecha a sessão (handoff)
    GET    /api/config               config efetiva (padrão + local)
    PUT    /api/config               grava SÓ config/local.json (order, max_open_chats,
                                     backends.<id>.<campos>)
    GET    /api/files?root=&path=    lista a pasta ou lê o arquivo (preso em `root`, NFR3)
    PUT    /api/files                {root, path, content, expected_mtime, expected_size, force?}
    POST   /api/open-in-editor       {root, path?} abre no Cursor (ou VS Code)
    POST   /api/pick-folder          {} abre o diálogo de pasta do Windows -> {path} (null = cancelou)
    GET    /api/skills?dir=          [{name, description, source: global|projeto}] para o `/` do campo
    GET    /api/pick-folder/last     {path} a última pasta escolhida (null = nenhuma ou não vale mais)
    GET    /                         web/index.html (ou uma página de texto) e arquivos de web/

Segurança (NFR2): bind só em 127.0.0.1, sem reuso de porta; `Host` tem de ser
127.0.0.1 ou localhost (DNS rebinding); `Origin`, se vier, tem de ser a do próprio
servidor; sem CORS; pedidos que mudam estado exigem `Content-Type: application/json`;
corpo até 1 MB (6 MB só em PUT /api/files); erros em JSON sem traceback e com chaves mascaradas; o log de acesso
tem método, caminho e status, nunca o corpo. `key_file`/`base_url` não são editáveis
por HTTP: a página não pode apontar a chave de um provedor para outro host.
"""
import contextlib
import copy
import errno
import json
import mimetypes
import os
import re
import select
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from . import backends as backends_mod
from . import chain, chats, config as config_mod, doctor, files, keys, memory, models, paths, pick_folder, procs, quota
from . import agent_tools, approval, cli_backends, commands, file_actions, quota_claude, skills, subagents
from .logsetup import get_logger

DEFAULT_PORT = 5297
HOST = "127.0.0.1"
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
LOCAL_PEERS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
MAX_BODY = 1024 * 1024
LINGER_SECONDS = 3            # quanto esperar o cliente terminar de enviar um corpo recusado antes de fechar
MAX_FILE_BODY = 6 * 1024 * 1024  # só PUT /api/files: 2 MB de texto escapado em JSON
WATCH_INTERVAL = 0.5  # segundos entre checagens de "o cliente ainda está aí?" durante o SSE
REQUEST_TIMEOUT = 60  # segundos de socket parado (cliente lento não prende a thread)
EDITABLE_BACKEND_FIELDS = ("enabled", "paid", "model", "daily_tokens", "daily_requests",
                           "max_output_tokens", "tools")
PATCHABLE_CHAT_FIELDS = ("backend", "model", "paid", "title", "mode", "pane", "project_dir", "mcp", "tier", "effort")
CREATE_CHAT_FIELDS = ("backend", "model", "pane", "project_dir", "mode", "paid", "mcp", "tier", "effort")
STATE_METHODS = ("POST", "PATCH", "PUT", "DELETE")
PLACEHOLDER_PAGE = (
    "AI Cockpit — a tela chega no Épico 05; use /api/…\n\n"
    "Rotas: /api/backends, /api/status, /api/chats, /api/chats/<id>, /api/chats/<id>/messages, /api/config\n"
)
_WINDOWS_BIND_CODES = (10048, 10013)  # WSAEADDRINUSE, WSAEACCES (porta tomada em modo exclusivo)

log = get_logger("server")


class PortBusy(OSError):
    """A porta já está com outro processo; o servidor nunca tenta outra."""


class HttpError(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}


# ---------------------------------------------------------------- config (PUT)

def _read_local(config_dir):
    path = config_dir / "local.json"
    if not path.is_file():
        return {}
    data = config_mod._load_json(path)  # ConfigError se estiver estragado
    config_mod._check_shape(data, path, partial=True)
    return data


def update_local_config(config_dir, body):
    """Aplica `body` (já como dict) ao config/local.json, validado antes de gravar.

    Devolve a config efetiva nova. ValueError = pedido inválido (nada gravado);
    ConfigError = arquivo atual ilegível (nada gravado).
    """
    if not isinstance(body, dict) or not body:
        raise ValueError("corpo deve ser um objeto com 'order' e/ou 'backends'")
    extra = sorted(set(body) - {"order", "backends", "max_open_chats"})
    if extra:
        raise ValueError("campo não editável: " + ", ".join(extra))
    default_path = config_dir / "backends.json"
    default = config_mod._load_json(default_path)
    config_mod._check_shape(default, default_path, partial=False)
    local = copy.deepcopy(_read_local(config_dir))
    known = set(default["backends"]) | set(local.get("backends", {}))

    if "order" in body:
        order = body["order"]
        if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
            raise ValueError("'order' deve ser uma lista de ids")
        unknown = [x for x in order if x not in known]
        if unknown:
            raise ValueError("'order' cita backend inexistente: " + ", ".join(unknown))
        local["order"] = list(order)

    if "max_open_chats" in body:
        local["max_open_chats"] = body["max_open_chats"]  # _check_shape valida (1–20, sem bool)

    if "backends" in body:
        patch = body["backends"]
        if not isinstance(patch, dict):
            raise ValueError("'backends' deve ser um objeto")
        for backend_id, fields in patch.items():
            if backend_id not in known:
                raise ValueError(f"backend desconhecido: {backend_id}")
            if not isinstance(fields, dict):
                raise ValueError(f"backend '{backend_id}' deve ser um objeto")
            bad = sorted(set(fields) - set(EDITABLE_BACKEND_FIELDS))
            if bad:
                raise ValueError(
                    f"backend '{backend_id}': campo não editável por HTTP: {', '.join(bad)}")
            if "model" in fields and (not isinstance(fields["model"], str)
                                      or not fields["model"].strip()):
                raise ValueError(f"backend '{backend_id}': 'model' deve ser texto não vazio")
            if "tools" in fields and not isinstance(fields["tools"], bool):
                raise ValueError(f"backend '{backend_id}': 'tools' deve ser true/false")
            local.setdefault("backends", {}).setdefault(backend_id, {}).update(fields)

    local_path = config_dir / "local.json"
    try:
        config_mod._check_shape(local, local_path, partial=True)
    except config_mod.ConfigError as exc:
        raise ValueError(str(exc)) from None
    merged = config_mod.merge_config(default, local)
    unknown = [x for x in merged["order"] if x not in merged["backends"]]
    if unknown:
        raise ValueError("'order' cita backend inexistente: " + ", ".join(unknown))
    data = json.dumps(local, ensure_ascii=False, indent=2).encode("utf-8")
    chats._atomic_write(local_path, data)  # temporário + fsync + os.replace
    log.info("config/local.json gravado (%d bytes)", len(data))
    return config_mod.load_config(config_dir)


# ---------------------------------------------------------------- servidor

class CockpitServer(ThreadingHTTPServer):
    allow_reuse_address = False  # Windows: reuso deixaria 2 servidores na mesma porta
    daemon_threads = True

    def __init__(self, port, *, config=None, backends=None, web_dir=None):
        self._config = config
        self._backends = backends
        self.web_dir = web_dir if web_dir is not None else paths.project_root() / "web"
        self._busy = {}  # chat_id -> epoch em que o pedido começou
        self._busy_guard = threading.Lock()
        self.config_lock = threading.Lock()
        super().__init__((HOST, port), Handler)
        approval.registry.set_server_url(f"http://{HOST}:{self.port}")  # a ponte do Claude Code volta aqui

    @property
    def port(self):
        return self.server_address[1]

    def get_config(self):
        return self._config if self._config is not None else config_mod.load_config()

    def get_backends(self, config):
        if self._backends is not None:
            return self._backends
        return backends_mod.load_backends(config)

    def server_close(self):
        """Fecha o socket e derruba os subprocessos de CLI que ainda vivem (NFR8)."""
        procs.kill_all()
        super().server_close()

    def claim_chat(self, chat_id):
        """True se o chat estava livre (e agora é seu); False se já há um pedido nele."""
        with self._busy_guard:
            if chat_id in self._busy:
                return False
            self._busy[chat_id] = time.time()
            return True

    def release_chat(self, chat_id):
        with self._busy_guard:
            self._busy.pop(chat_id, None)

    def is_busy(self, chat_id):
        with self._busy_guard:
            return chat_id in self._busy

    def running_since(self, chat_id):
        """Epoch (s) em que o pedido em andamento deste chat começou, ou None (Story 9.4)."""
        with self._busy_guard:
            return self._busy.get(chat_id)


def make_server(port=DEFAULT_PORT, *, config=None, backends=None, web_dir=None):
    """Cria o servidor (já ouvindo). Porta ocupada = PortBusy; nunca tenta outra."""
    try:
        return CockpitServer(port, config=config, backends=backends, web_dir=web_dir)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in _WINDOWS_BIND_CODES:
            raise PortBusy(f"porta {port} ocupada; feche o outro cockpit") from None
        raise


def _say(message):
    print(message, flush=True)


def serve(port=DEFAULT_PORT, *, announce=_say):
    """Sobe o servidor e fica nele até Ctrl+C. PortBusy sobe para quem chamou."""
    server = make_server(port)
    try:
        announce(f"AI Cockpit em http://{HOST}:{server.port}  (Ctrl+C para fechar)")
        log.info("servidor ouvindo em %s:%d", HOST, server.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        server.server_close()
        log.info("servidor encerrado")
    announce("AI Cockpit encerrado")


# ---------------------------------------------------------------- handler

_ID = r"([^/]+)"


class Handler(BaseHTTPRequestHandler):
    server_version = "AICockpit"
    sys_version = ""
    protocol_version = "HTTP/1.0"  # uma conexão por pedido: o SSE termina fechando
    timeout = REQUEST_TIMEOUT
    _body_read = False

    # ---- log de acesso: método, caminho e status; nunca corpo, nunca query

    def log_request(self, code="-", size="-"):
        path = urlsplit(getattr(self, "path", "") or "").path
        log.info("%s %s %s", getattr(self, "command", None) or "-", path, code)

    def log_error(self, format, *args):  # noqa: A002 - assinatura da base
        log.warning("pedido malformado: %s", format % args if args else format)

    def log_message(self, format, *args):  # noqa: A002
        log.info(format, *args)

    # ---- respostas

    def _common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status, payload, headers=None):
        data = keys.mask_secrets(json.dumps(payload, ensure_ascii=False)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._common_headers()
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._common_headers()
        self.end_headers()
        self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        """Erros do protocolo (linha de pedido ruim, método desconhecido) em JSON."""
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "erro"
        try:
            self._send_json(code, {"error": keys.mask_secrets(message or phrase)})
        except OSError:
            pass
        self.close_connection = True

    # ---- guardas

    def _check_host(self):
        raw = self.headers.get("Host")
        if not raw:
            raise HttpError(421, "cabeçalho Host ausente")
        host, sep, port = raw.rpartition(":") if ":" in raw else (raw, "", "")
        if sep and not port.isdigit():
            raise HttpError(421, "Host não permitido")
        if host.lower() not in ALLOWED_HOSTS or (sep and int(port) != self.server.port):
            raise HttpError(421, "Host não permitido")

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin is None:
            return
        allowed = {f"http://{h}:{self.server.port}" for h in ALLOWED_HOSTS}
        if origin.lower() not in allowed:
            raise HttpError(403, "Origin não permitida")

    def _check_content_type(self):
        value = self.headers.get("Content-Type", "")
        if value.split(";")[0].strip().lower() != "application/json":
            raise HttpError(415, "use Content-Type: application/json")

    def finish(self):
        """Fechamento do socket. Corpo RECUSADO sem leitura (413: "recusa antes de ler") com o cliente ainda
        enviando: fechar de uma vez faz o Windows mandar RST, que apaga do lado do cliente a resposta que
        ele ainda não leu (ConnectionAbortedError no `PUT /api/config` de 1,5 MB, intermitente conforme a
        carga da máquina). Aqui a resposta já saiu: avisa o fim do envio (FIN) e escuta o resto por no
        máximo LINGER_SECONDS, então fecha. Quem declarou o corpo e não manda nada (o teste dos "1 MB + 1")
        fecha o lado dele e a espera acaba na hora."""
        refused = getattr(self, "_refused_body", 0)
        if refused:
            sock = self.connection
            try:
                sock.shutdown(socket.SHUT_WR)
                sock.settimeout(0.5)
                deadline = time.monotonic() + LINGER_SECONDS
                left = refused
                while left > 0 and time.monotonic() < deadline:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass
        super().finish()

    def _drain_body(self):
        """Lê (e joga fora) um corpo pequeno que não foi consumido, para o cliente
        receber o erro em vez de um reset de conexão."""
        if self._body_read:
            return
        self._body_read = True
        raw = self.headers.get("Content-Length", "")
        if raw.isdigit() and 0 < int(raw) <= 65536:
            try:
                self.rfile.read(int(raw))
            except OSError:
                pass

    def _read_json(self, limit=MAX_BODY):
        self._body_read = True
        if self.headers.get("Transfer-Encoding"):
            raise HttpError(400, "Transfer-Encoding não suportado; envie Content-Length")
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise HttpError(411, "falta Content-Length")
        if not raw.isdigit():
            raise HttpError(400, "Content-Length inválido")
        length = int(raw)
        if length > limit:
            self._refused_body = length  # a resposta sai SEM ler; `finish` faz o fechamento sem RST
            raise HttpError(413, f"corpo passa de {limit} bytes")
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            raise HttpError(400, "corpo incompleto")
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise HttpError(400, "JSON inválido") from None
        if not isinstance(data, dict):
            raise HttpError(400, "o corpo deve ser um objeto JSON")
        return data

    # ---- despacho

    def _routes(self):
        return [
            (re.compile(r"/api/backends"), {"GET": self._get_backends}),
            (re.compile(r"/api/models"), {"GET": self._get_models}),
            (re.compile(r"/api/status"), {"GET": self._get_status}),
            (re.compile(r"/api/chats"), {"GET": self._list_chats, "POST": self._create_chat}),
            (re.compile(r"/api/chats/" + _ID), {"GET": self._get_chat, "PATCH": self._patch_chat,
                                                "DELETE": self._delete_chat}),
            (re.compile(r"/api/chats/" + _ID + r"/messages"), {"POST": self._post_message}),
            (re.compile(r"/api/chats/" + _ID + r"/memory/close"), {"POST": self._close_memory}),
            (re.compile(r"/api/chats/" + _ID + r"/approval"), {"POST": self._post_approval}),
            (re.compile(r"/api/approval/bridge"), {"POST": self._approval_bridge}),
            (re.compile(r"/api/delegate/bridge"), {"POST": self._delegate_bridge}),
            (re.compile(r"/api/memory"), {"GET": self._get_memory}),
            (re.compile(r"/api/config"), {"GET": self._get_config, "PUT": self._put_config}),
            (re.compile(r"/api/files"), {"GET": self._get_files, "PUT": self._put_files}),
            (re.compile(r"/api/open-in-editor"), {"POST": self._open_in_editor}),
            (re.compile(r"/api/files/(new|rename|delete|copy|move|reveal|open-with|open-browser|terminal)"),
             {"POST": self._file_action}),
            (re.compile(r"/api/files/(refs|history|at)"), {"GET": self._file_query}),
            (re.compile(r"/api/pick-folder"), {"POST": self._pick_folder}),
            (re.compile(r"/api/skills"), {"GET": self._get_skills}),
            (re.compile(r"/api/commands"), {"GET": self._get_commands}),
            (re.compile(r"/api/chats/" + _ID + r"/command"), {"POST": self._chat_command}),
            (re.compile(r"/api/pick-folder/last"), {"GET": self._last_folder}),
        ]

    def _handle(self, method):
        try:
            self._check_host()
            self._check_origin()
            path = urlsplit(self.path).path
            if method in STATE_METHODS:
                self._check_content_type()
            for pattern, methods in self._routes():
                match = pattern.fullmatch(path)
                if match is None:
                    continue
                handler = methods.get(method)
                if handler is None:
                    raise HttpError(405, "método não permitido",
                                    {"Allow": ", ".join(methods)})
                handler(*match.groups())
                return
            if method == "GET" and not path.startswith("/api/"):
                self._serve_static(path)
                return
            if method in STATE_METHODS and not path.startswith("/api/"):
                raise HttpError(404, "não encontrado")
            raise HttpError(404, "rota não encontrada")
        except HttpError as exc:
            self._drain_body()
            self._send_json(exc.status, {"error": exc.message}, exc.headers)
        except config_mod.ConfigError as exc:
            self._send_json(500, {"error": f"config ilegível: {exc}"})
        except OSError:
            self.close_connection = True  # cliente foi embora; nada a responder
        except Exception as exc:  # noqa: BLE001 - nunca traceback para o cliente
            log.error("erro interno em %s %s: %s", method, urlsplit(self.path).path,
                      type(exc).__name__)
            try:
                self._send_json(500, {"error": "erro interno"})
            except OSError:
                pass

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")

    def do_PATCH(self):  # noqa: N802
        self._handle("PATCH")

    def do_PUT(self):  # noqa: N802
        self._handle("PUT")

    def do_DELETE(self):  # noqa: N802
        self._handle("DELETE")

    # ---- arquivos estáticos

    def _serve_static(self, path):
        web_root = self.server.web_dir
        if path in ("", "/"):
            index = web_root / "index.html"
            if index.is_file():
                self._send_bytes(200, "text/html; charset=utf-8", index.read_bytes())
            else:
                self._send_bytes(200, "text/plain; charset=utf-8", PLACEHOLDER_PAGE.encode("utf-8"))
            return
        rel = unquote(path).lstrip("/")
        if "\x00" in rel:
            raise HttpError(404, "não encontrado")
        try:
            root = web_root.resolve()
            target = (web_root / rel).resolve()
            inside = target.is_relative_to(root)
        except (OSError, ValueError):
            raise HttpError(404, "não encontrado") from None
        if not inside or not target.is_file():
            raise HttpError(404, "não encontrado")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send_bytes(200, ctype, target.read_bytes())

    # ---- rotas

    def _get_backends(self):
        config = self.server.get_config()
        status = doctor.status(config)
        known = self.server.get_backends(config)
        for backend_id, entry in status.items():  # "só conversa" quando false (Story 9.6)
            entry["tools"] = bool(getattr(known.get(backend_id), "tools", False))
        self._send_json(200, status)

    def _get_models(self):
        """Os níveis de modelo por backend (Épico 10, 5.1/6) com o resultado da medição da 10.1."""
        self._send_json(200, models.all_tier_options())

    def _get_status(self):
        """Saldo de cada backend. Roda na thread do handler (o servidor é multithread): a
        leitura do Codex abre um processo e não segura os outros pedidos."""
        query = parse_qs(urlsplit(self.path).query)
        paid = query.get("paid", [""])[-1] in ("1", "true")
        config = self.server.get_config()
        known = self.server.get_backends(config)
        # Story 10.6: leitura velha do Claude -> `claude -p "/usage"` em segundo plano (uma por vez, sem esperar:
        # esta resposta já sai com `reading: true`). Cada poll da tela com a janela aberta cumpre o "de 15 em 15 min".
        explicit = query.get("refresh", [""])[-1] == "claude"
        quota_claude.usage_reader.maybe_refresh(known.get("claude_code"), explicit=explicit)
        entries = quota.status_all(config, known, paid=paid)
        mcp_backends = sorted(bid for bid, b in self.server.get_backends(config).items()
                              if getattr(b, "supports_mcp", False))
        self._send_json(200, {"backends": entries, "read_at": time.time(),
                              "mcp_backends": mcp_backends, "mcp_warning": cli_backends.MCP_COST_WARNING})

    def _get_memory(self):
        self._send_json(200, memory.status(self.server.get_config()))

    def _cli_ids(self):
        config = self.server.get_config()
        return {bid for bid, b in self.server.get_backends(config).items() if b.kind == "cli"}

    def _close_memory(self, chat_id):
        """Fecha a conversa na memória (grava o que falta + session-end). Não trava: o
        ai-memory fora do ar só devolve `recorded: false` e o estado fica no chat."""
        self._read_json()
        self._chat_or_error(chat_id)
        recorded = memory.close_chat(chat_id, self.server.get_config(), self._cli_ids())
        self._send_json(200, {"recorded": recorded, "memory": chats.load(chat_id).get("memory")})

    def _list_chats(self):
        rows = chats.list_chats()
        for row in rows:  # a tela marca o ponto animado de quem está rodando ao abrir a página
            since = self.server.running_since(row["id"])
            row["running"] = since is not None
            row["running_since"] = since
        self._send_json(200, {"chats": rows})

    def _backend_or_400(self, backend_id):
        config = self.server.get_config()
        known = self.server.get_backends(config)
        if not isinstance(backend_id, str) or backend_id not in known:
            raise HttpError(400, f"backend desconhecido: {keys.mask_secrets(str(backend_id))}")
        return known[backend_id]

    def _create_chat(self):
        body = self._read_json()
        extra = sorted(set(body) - set(CREATE_CHAT_FIELDS))
        if extra:
            raise HttpError(400, "campo desconhecido: " + ", ".join(extra))
        backend = self._backend_or_400(body.get("backend"))
        model = body["model"] if "model" in body else backend.model
        options = {k: body[k] for k in ("pane", "project_dir", "mode", "paid", "mcp", "tier", "effort") if k in body}
        try:
            chat = chats.new_chat(backend.id, model, **options)
        except ValueError as exc:
            raise HttpError(400, str(exc)) from None
        self._send_json(201, chat)

    def _chat_or_error(self, chat_id):
        try:
            chats.check_id(chat_id)
            return chats.load(chat_id)
        except chats.ChatNotFound as exc:
            raise HttpError(404, str(exc)) from None
        except chats.ChatCorrupt as exc:  # subclasse de ValueError: vem antes dele
            raise HttpError(500, str(exc)) from None
        except ValueError as exc:
            raise HttpError(400, str(exc)) from None

    def _get_chat(self, chat_id):
        chat = dict(self._chat_or_error(chat_id))
        since = self.server.running_since(chat_id)
        chat["running"] = since is not None
        chat["running_since"] = since
        chat["pending_approvals"] = approval.registry.pending_for(chat_id)  # a tela redesenha os cartões
        chat["allow_always"] = approval.registry.always_for(chat_id)
        self._send_json(200, chat)

    def _patch_chat(self, chat_id):
        body = self._read_json()
        self._chat_or_error(chat_id)
        if not body:
            raise HttpError(400, "nenhum campo para mudar")
        extra = sorted(set(body) - set(PATCHABLE_CHAT_FIELDS))
        if extra:
            raise HttpError(400, "campo não permitido: " + ", ".join(extra))
        if "backend" in body:
            self._backend_or_400(body["backend"])
        if body.get("tier") is not None:
            self._check_tier_selectable(body["tier"], body.get("backend") or self._chat_or_error(chat_id).get("backend"))
        try:
            chat = chats.set_fields(chat_id, **body)
        except chats.ChatNotFound as exc:
            raise HttpError(404, str(exc)) from None
        except chats.ChatCorrupt as exc:
            raise HttpError(500, str(exc)) from None
        except ValueError as exc:
            raise HttpError(400, str(exc)) from None
        self._send_json(200, chat)

    @staticmethod
    def _check_tier_selectable(tier, backend_id):
        """Nível cinza (falha PERMANENTE na medição da 10.1) não é selecionável: 400 com o motivo."""
        for option in models.tier_options(backend_id):
            if option["tier"] == tier and not option["selectable"]:
                raise HttpError(400, f"o nível '{tier}' ({option['model']}) não está disponível em {backend_id}: "
                                     + keys.mask_secrets(str(option["why"] or "falhou na medição")))

    def _delete_chat(self, chat_id):
        self._chat_or_error(chat_id)
        if self.server.is_busy(chat_id):
            raise HttpError(409, "chat ocupado")
        memory.close_chat(chat_id, self.server.get_config(), self._cli_ids())
        try:
            chats.delete(chat_id)
            approval.registry.close_chat(chat_id)  # "permitir sempre" e tokens morrem com o chat
        except chats.ChatNotFound as exc:
            raise HttpError(404, str(exc)) from None
        self._send_json(200, {"deleted": chat_id})

    def _get_config(self):
        config = self.server.get_config()
        if "max_open_chats" not in config:
            config = {**config, "max_open_chats": config_mod.DEFAULT_MAX_OPEN_CHATS}
        self._send_json(200, config)

    # ---- arquivos do projeto (editor da tela; a lógica e a prisão de pasta estão em files.py)

    def _files_call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except files.FileError as exc:
            self._drain_body()
            self._send_json(exc.status, {"error": exc.message, **exc.extra})
            return None

    def _get_files(self):
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        root = query.get("root", [None])[-1]
        result = self._files_call(files.get, root, query.get("path", [""])[-1])
        if result is not None:
            self._send_json(200, result)

    def _put_files(self):
        body = self._read_json(MAX_FILE_BODY)
        result = self._files_call(
            files.save, body.get("root"), body.get("path"), body.get("content"),
            body.get("expected_mtime"), body.get("expected_size"), body.get("force", False))
        if result is not None:
            self._send_json(200, result)

    def _file_action(self, action):
        """Botão direito da árvore (Story 9.3); a lógica e as travas estão em file_actions.py/files.py."""
        if action in file_actions.LAUNCHERS:
            self._check_local_peer()
        body = self._read_json()
        result = self._files_call(file_actions.run_post, action, body)
        if result is not None:
            self._send_json(200, result)

    def _file_query(self, action):
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        result = self._files_call(file_actions.run_get, action, query)
        if result is not None:
            self._send_json(200, result)

    def _open_in_editor(self):
        body = self._read_json()
        result = self._files_call(files.open_in_editor, body.get("root"), body.get("path"))
        if result is not None:
            self._send_json(200, result)

    def _check_local_peer(self):
        """Diálogo de pasta só para quem está NESTA máquina (o bind já é 127.0.0.1; é a 2ª trava)."""
        peer = (self.client_address or ("",))[0]
        if peer not in LOCAL_PEERS:
            raise HttpError(403, "só aceito chamada local (127.0.0.1)")

    def _get_commands(self):
        """Lista do `/` do campo (Story 9.5): comandos do Claude Code, skills e comandos do cockpit.
        `chat` diz o backend (só no Claude Code os embutidos rodam) e a pasta das skills."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        chat_id = query.get("chat", [""])[-1]
        is_claude, folder = False, None
        if chat_id:
            chat = self._chat_or_error(chat_id)
            backend = self.server.get_backends(self.server.get_config()).get(chat.get("backend"))
            is_claude = isinstance(backend, cli_backends.ClaudeCodeBackend)
            if (chat.get("project_dir") or "").strip():
                try:
                    folder = str(files.resolve_root(chat["project_dir"]))
                except files.FileError:
                    folder = None
        self._send_json(200, commands.list_commands(is_claude_code=is_claude, folder=folder))

    def _chat_command(self, chat_id):
        """/clear e /compact: a conversa antiga fica guardada em outro chat; o chat volta atualizado."""
        body = self._read_json()
        self._chat_or_error(chat_id)
        config = self.server.get_config()
        try:
            result = commands.run_chat_command(
                body.get("name"), chat_id, config=config,
                close_memory=lambda: memory.close_chat(chat_id, config, self._cli_ids()))
        except commands.CommandError as exc:
            raise HttpError(exc.status, exc.message) from None
        self._send_json(200, result)

    def _get_skills(self):
        """Skills e comandos que o `/` do campo oferece. `dir` (opcional) passa pelas mesmas
        travas do files.py; sem `dir`, só as globais."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        folder = query.get("dir", [""])[-1]
        root = None
        if folder.strip():
            try:
                root = str(files.resolve_root(folder))
            except files.FileError as exc:
                raise HttpError(exc.status, exc.message.replace("'root'", "'dir'")) from None
        self._send_json(200, skills.list_skills(root))

    def _pick_folder(self):
        self._check_local_peer()
        if self.headers.get("Content-Length", "0") != "0":
            self._read_json()      # corpo é opcional ({} ou vazio); se vier, tem de ser um objeto JSON
        self._body_read = True
        try:
            result = pick_folder.pick()
        except pick_folder.PickError as exc:
            raise HttpError(exc.status, exc.message) from None
        self._send_json(200, result)

    def _last_folder(self):
        self._check_local_peer()
        self._send_json(200, {"path": pick_folder.last()})

    def _put_config(self):
        body = self._read_json()
        with self.server.config_lock:
            try:
                effective = update_local_config(paths.config_dir(), body)
            except config_mod.ConfigError as exc:  # subclasse de ValueError: vem antes dele
                raise HttpError(500, f"config atual ilegível: {exc}") from None
            except ValueError as exc:
                raise HttpError(400, str(exc)) from None
        self._send_json(200, effective)

    # ---- SSE

    def _post_message(self, chat_id):
        body = self._read_json()
        extra = sorted(set(body) - {"text"})
        if extra:
            raise HttpError(400, "campo desconhecido: " + ", ".join(extra))
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HttpError(400, "mensagem vazia")
        chat = self._chat_or_error(chat_id)
        config = self.server.get_config()
        backends = self.server.get_backends(config)
        own = backends.get(chat.get("backend"))
        if own is not None and own.kind == "cli" and not own.usable_for(chat)[0]:
            # CLI sem pasta: o servidor nunca escolhe uma pasta no lugar dele (nem cai calado em outra IA)
            raise HttpError(409, f"o chat usa {own.id} (agente de CLI) e precisa de uma pasta de projeto: "
                                 "escolha a pasta antes de enviar")
        if not self.server.claim_chat(chat_id):
            raise HttpError(409, "chat ocupado")
        try:
            config = self.server.get_config()
            backends = self.server.get_backends(config)
            approval.registry.attach(chat_id, self._write_event)
            self._stream(chain.run(chat_id, text, config=config, backends=backends),
                         on_disconnect=lambda: (agent_tools.cancel(chat_id), approval.registry.cancel_chat(chat_id),
                                                procs.kill_tag(chat_id)))
        finally:
            approval.registry.end_request(chat_id)
            self.server.release_chat(chat_id)

    def _write_event(self, event):
        payload = keys.mask_secrets(json.dumps(event, ensure_ascii=False))
        data = f"event: {event['type']}\ndata: {payload}\n\n".encode("utf-8")
        with getattr(self, "_write_lock", None) or contextlib.nullcontext():  # a ponte de permissão escreve de outra thread
            self.wfile.write(data)
            self.wfile.flush()

    def _post_approval(self, chat_id):
        """O dono respondeu ao cartão: `{id, answer: allow | allow_always | deny}` (Story 9.7)."""
        body = self._read_json()
        extra = sorted(set(body) - {"id", "answer"})
        if extra:
            raise HttpError(400, "campo desconhecido: " + ", ".join(extra))
        self._chat_or_error(chat_id)
        try:
            answer = approval.registry.answer(chat_id, body.get("id"), body.get("answer"))
        except approval.ApprovalError as exc:
            raise HttpError(exc.status, exc.message) from None
        self._send_json(200, {"ok": True, "answer": answer})

    def _approval_bridge(self):
        """Chamada da ponte MCP do Claude Code (`approval_bridge.py`): só local, só com o token do pedido.
        Fica parada até o dono responder (ou o pedido terminar) e devolve `{decision, message}`."""
        self._check_local_peer()
        body = self._read_json()
        chat_id = approval.registry.chat_for_token(self.headers.get("X-Cockpit-Token"))
        if chat_id is None:
            raise HttpError(403, "token de permissão inválido ou vencido")
        chat = chats.load(chat_id) if chat_id else {}
        action, target, detail, diff = approval.describe_claude_tool(
            body.get("tool_name"), body.get("input"), chat.get("project_dir"))
        tool_use_id = body.get("tool_use_id") if isinstance(body.get("tool_use_id"), str) else None
        # subagente do `delegar` (CLI): o nome dele vem no token da ponte (Story 10.4)
        sub = approval.registry.token_info(self.headers.get("X-Cockpit-Token"))["subagent"]
        answer = approval.registry.ask(chat_id, action, target, detail, diff, backend=chat.get("backend") or "claude_code",
                                       tool_use_id=tool_use_id, subagent=sub)
        if answer == "deny":
            self._send_json(200, {"decision": "deny", "message": "O dono negou esta ação (ou o pedido foi parado)."})
        else:
            self._send_json(200, {"decision": "allow"})

    def _delegate_bridge(self):
        """Chamada da ponte MCP do `delegar` do Claude Code FCC (`delegate_bridge.py`): só local, só com o token do
        pedido. Roda os subagentes em threads (cartões no stream e no chat) e fica parada até todos terminarem."""
        self._check_local_peer()
        body = self._read_json()
        token = self.headers.get("X-Cockpit-Token")
        chat_id = approval.registry.chat_for_token(token)
        delegator = approval.registry.token_info(token)["delegator"]
        if chat_id is None or delegator is None:
            raise HttpError(403, "token do delegar inválido ou vencido")
        try:
            entries = delegator.parse(body)
        except ValueError as exc:
            raise HttpError(400, str(exc)) from None
        try:
            results = delegator.run_sync(entries, subagents.bridge_emitter(chat_id))
        except (agent_tools.Cancelled, chats.ChatNotFound):
            delegator.cancel_all.set()
            self._send_json(200, {"text": "ERRO: o dono apertou Parar; os subagentes foram parados.", "ok": False})
            return
        text = delegator.format(results, delegator.cfg["result_chars"])
        self._send_json(200, {"text": text, "ok": any(r["state"] == "done" for r in results)})

    def _watch_disconnect(self, on_disconnect):
        """Thread que avisa quando o cliente fecha a conexão mesmo sem evento para escrever
        (agente numa ferramenta longa): `on_disconnect` derruba o subprocesso, o gerador
        termina e o servidor segue. Devolve o Event que encerra a vigia."""
        done = threading.Event()
        sock = self.connection

        def watch():
            while not done.wait(WATCH_INTERVAL):
                try:
                    readable, _, _ = select.select([sock], [], [], 0)
                    if readable and sock.recv(1, socket.MSG_PEEK) == b"":
                        break
                except (OSError, ValueError):
                    break
            else:
                return
            if not done.is_set():
                log.info("cliente fechou a conexão; derrubando o subprocesso")
                on_disconnect()

        threading.Thread(target=watch, daemon=True).start()
        return done

    def _stream(self, gen, on_disconnect=None):
        """Repassa cada evento da cadeia. Cliente que some = para e fecha o gerador."""
        self._write_lock = threading.Lock()
        watcher = self._watch_disconnect(on_disconnect) if on_disconnect else None
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.flush()
            try:
                for event in gen:
                    self._write_event(event)
            except OSError:
                log.info("cliente fechou o stream no meio")
                self.close_connection = True
            except Exception as exc:  # noqa: BLE001 - erro depois do 200: vai como evento
                log.error("erro no stream: %s", type(exc).__name__)
                try:
                    self._write_event({"type": "error", "message": "erro interno"})
                except OSError:
                    pass
        finally:
            if watcher is not None:
                watcher.set()
            gen.close()
