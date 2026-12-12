"""`fcc-server` falso para os testes da Story 2.3 (nunca toca provedor nem rede externa).

Lê HOST/PORT/MODEL do ambiente como o FCC de verdade, serve `GET /health` e
`POST /v1/chat/completions` (resposta fixa) e sobe um FILHO que dorme, como o launcher do
FCC faz com o Python que escuta a porta. Se FAKE_FCC_PIDS existir, grava lá {pai, filho, ambiente}
para os testes conferirem a morte da árvore e o que o servidor recebeu no ambiente.
Com FAKE_FCC_EXIT=<n> sai na hora com esse código (subida que falha).
"""
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "healthy"})
        else:
            self._send(404, {"error": "nao"})

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        if self.path == "/v1/chat/completions":
            self._send(200, {"object": "chat.completion", "model": body.get("model"),
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": "PONG",
                                                      "reasoning_content": "pensando"}}],
                             "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}})
        else:
            self._send(404, {"error": "nao"})


def main():
    code = os.environ.get("FAKE_FCC_EXIT")
    if code:
        print("falha de subida simulada", file=sys.stderr)
        sys.exit(int(code))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    pids = os.environ.get("FAKE_FCC_PIDS")
    if pids:
        with open(pids, "w", encoding="utf-8") as handle:
            json.dump({"parent": os.getpid(), "child": child.pid,
                       "env": {k: os.environ.get(k) for k in (
                           "HOST", "PORT", "MODEL", "NVIDIA_NIM_API_KEY", "FCC_OPEN_BROWSER",
                           "ANTHROPIC_BASE_URL")}}, handle)
    server = ThreadingHTTPServer((os.environ.get("HOST", "127.0.0.1"), int(os.environ["PORT"])), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
