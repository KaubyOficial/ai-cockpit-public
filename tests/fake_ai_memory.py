"""`ai-memory serve` falso para os testes da Story 4.1 (nunca toca rede externa nem o servidor do dono).

Lê AI_MEMORY_BIND (host:porta) como o ai-memory de verdade, serve `GET /healthz` ->
`{"status": "ok"}` (`/health` é 404, como no real) e sobe um FILHO que dorme. Se
FAKE_AI_MEMORY_PIDS existir, grava lá {pai, filho, argv, ambiente} para os testes conferirem a
morte da árvore, os argumentos e as chaves que o servidor recebeu. Com FAKE_AI_MEMORY_EXIT=<n>
sai na hora com esse código (subida que falha).
"""
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body, code = (b'{"status":"ok"}', 200) if self.path == "/healthz" else (b'{"error":"nao"}', 404)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    code = os.environ.get("FAKE_AI_MEMORY_EXIT")
    if code:
        print("falha de subida simulada", file=sys.stderr)
        sys.exit(int(code))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    pids = os.environ.get("FAKE_AI_MEMORY_PIDS")
    if pids:
        with open(pids, "w", encoding="utf-8") as handle:
            json.dump({"parent": os.getpid(), "child": child.pid, "argv": sys.argv[1:],
                       "env": {k: os.environ.get(k) for k in (
                           "AI_MEMORY_BIND", "LLM_API_KEY", "GEMINI_API_KEY")}}, handle)
    host, _, port = os.environ["AI_MEMORY_BIND"].rpartition(":")
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
