"""ai-memory FALSO para os testes da Story 4.3 (rotas medidas no spike 0.4, §4).

Serve em 127.0.0.1 numa porta livre: `/healthz` (sem token) e, com `Authorization: Bearer`,
`GET /api/v1/workspaces/<w>/projects/<p>/handoffs|recent|pages/<path>`, `GET /api/v1/search`,
`POST /mcp` (só `memory_write_page`) e `POST /hook/batch`. Guarda tudo o que recebe em
`requests` para o teste conferir (nunca o token). Projeto que nunca recebeu nada devolve 404,
como o ai-memory real faz com escopo inexistente.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

TOKEN = "tok-falso-0123456789"


class FakeMemory:
    def __init__(self, token=TOKEN, delay=0.0):
        self.token = token
        self.delay = delay            # segundos de atraso antes de responder (teste de prazo)
        self.requests = []            # {"method", "path", "body"} em ordem
        self.handoffs = {}            # (ws, proj) -> [handoff]
        self.pages = {}               # (ws, proj) -> {path: {title, body}}
        self.batches = []             # itens recebidos em /hook/batch
        self.fail_batch = False
        self.stopped = False
        self.consumed = False         # vira True se alguém chamar uma rota que consome handoff
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:  # o cliente desistiu (teste de prazo)
                    pass

            def _auth(self):
                return self.headers.get("Authorization") == "Bearer " + owner.token

            def _body(self):
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size) if size else b""
                return json.loads(raw.decode("utf-8")) if raw else None

            def _handle(self, method):
                if owner.delay:
                    time.sleep(owner.delay)
                parts = urlsplit(self.path)
                path = parts.path
                body = self._body() if method == "POST" else None
                owner.requests.append({"method": method, "path": self.path, "body": body})
                if path == "/healthz":
                    return self._send(200, {"status": "ok"})
                if not self._auth():
                    return self._send(401, {"error": "unauthorized"})
                if path.startswith("/handoff") or path.startswith("/brief"):
                    owner.consumed = path.startswith("/handoff")
                    return self._send(200, {})
                if method == "POST" and path == "/mcp":
                    return self._mcp(body)
                if method == "POST" and path == "/hook/batch":
                    if owner.fail_batch:
                        return self._send(500, {"error": "boom"})
                    owner.batches.extend(body)
                    return self._send(200, {"accepted": len(body), "results": [
                        {"index": i, "outcome": "stored"} for i in range(len(body))]})
                if method == "GET":
                    return self._read(unquote(path), parse_qs(parts.query))
                return self._send(404, {"error": "not found"})

            def _mcp(self, body):
                params = (body or {}).get("params", {})
                if params.get("name") != "memory_write_page":
                    text, error = "tool desconhecida", True
                else:
                    args = params["arguments"]
                    scope = (args["workspace"], args["project"])
                    owner.pages.setdefault(scope, {})[args["path"]] = {
                        "title": args.get("title", ""), "body": args["body"]}
                    text, error = json.dumps({"page_id": "p1"}), False
                self._send(200, {"jsonrpc": "2.0", "id": 1, "result": {
                    "content": [{"type": "text", "text": text}], "isError": error}})

            def _read(self, path, query):
                if path == "/api/v1/search":
                    scope = (query.get("workspace", [""])[0], query.get("project", [""])[0])
                    if scope not in owner.pages and scope not in owner.handoffs:
                        return self._send(404, {"error": "project not found"})
                    words = [w.strip('"').lower() for w in query.get("q", [""])[0].split(" OR ")]
                    hits = [{"path": p, "title": v["title"], "snippet": v["body"][:80]}
                            for p, v in owner.pages.get(scope, {}).items()
                            if any(w and w in (v["title"] + v["body"]).lower() for w in words)]
                    return self._send(200, hits)
                prefix = "/api/v1/workspaces/"
                if not path.startswith(prefix):
                    return self._send(404, {"error": "not found"})
                rest = path[len(prefix):].split("/", 3)
                if len(rest) < 4 or rest[1] != "projects":
                    return self._send(404, {"error": "not found"})
                workspace = rest[0]
                project, _, tail = rest[2], None, rest[3]
                scope = (workspace, project)
                if scope not in owner.pages and scope not in owner.handoffs:
                    return self._send(404, {"error": f"project '{project}' not found"})
                if tail == "handoffs":
                    items = [h for h in owner.handoffs.get(scope, []) if h.get("state") == "open"]
                    return self._send(200, {"handoffs": items})
                if tail == "recent":
                    pages = [{"path": p, "title": v["title"]} for p, v in
                             reversed(list(owner.pages.get(scope, {}).items()))]
                    return self._send(200, pages)
                if tail.startswith("pages/"):
                    page = owner.pages.get(scope, {}).get(tail[len("pages/"):])
                    if page is None:
                        return self._send(404, {"error": "page not found"})
                    return self._send(200, {"path": tail[len("pages/"):], "title": page["title"],
                                            "body_markdown": page["body"]})
                return self._send(404, {"error": "not found"})

            def do_GET(self):  # noqa: N802
                self._handle("GET")

            def do_POST(self):  # noqa: N802
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        """Para o servidor (idempotente: o teste pode parar antes do fixture parar de novo)."""
        if self.stopped:
            return
        self.stopped = True
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [r["path"].split("?")[0] for r in self.requests]
