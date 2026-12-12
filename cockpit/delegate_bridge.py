"""Ponte MCP (stdio) do `delegar` do cockpit para o Claude Code FCC (Story 10.4). Roda como filho do `claude`.

O modelo do Claude Code chama a ferramenta `delegar` (`mcp__cockpit_delegate__delegar`) com `{tarefas: [...]}`. Esta ponte
NÃO roda subagente nenhum: repassa as tarefas ao servidor do cockpit (`COCKPIT_DELEGATE_URL`, só 127.0.0.1) com o TOKEN
deste pedido (`COCKPIT_DELEGATE_TOKEN`; vale só enquanto o pedido de chat existe) e fica esperando o texto final dos
subagentes, que o servidor roda em threads (cartões no chat, aprovação no mesmo cartão, "Parar" para todos). Qualquer
falha (servidor fora, token vencido, resposta estranha) volta como erro da ferramenta: nunca inventa resultado.

Só biblioteca padrão e nenhum import do pacote `cockpit` (roda como `python delegate_bridge.py`).
"""
import json
import os
import sys
import urllib.error
import urllib.request

PROTOCOL = "2025-11-25"
TOOL = {"name": "delegar",
        "description": ("Entrega tarefas independentes a subagentes do cockpit que rodam em paralelo na mesma pasta; "
                        "devolve o texto final de cada um."),
        "inputSchema": {"type": "object", "properties": {
            "tarefas": {"type": "array", "description": "cada item = um subagente",
                        "items": {"type": "object", "properties": {
                            "titulo": {"type": "string"},
                            "instrucao": {"type": "string", "description": "tarefa completa (ele não vê esta conversa)"},
                            "nivel": {"type": "string", "description": "simples|dia|parrudo|inteligente (padrão: o do chat)"},
                            "backend": {"type": "string", "description": "id do backend (padrão: a cadeia do chat)"}},
                            "required": ["titulo", "instrucao"]}}},
            "required": ["tarefas"]}}


def call_cockpit(arguments):
    """(texto, erro?) da chamada ao servidor do cockpit."""
    url = os.environ.get("COCKPIT_DELEGATE_URL", "")
    token = os.environ.get("COCKPIT_DELEGATE_TOKEN", "")
    if not url.startswith("http://127.0.0.1:") or not token:
        return "ERRO: a ponte não tem o endereço do cockpit; nada foi delegado.", True
    body = json.dumps({"tarefas": arguments.get("tarefas")}).encode("utf-8")
    request = urllib.request.Request(url.rstrip("/") + "/api/delegate/bridge", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "X-Cockpit-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=None) as response:  # os subagentes levam o tempo que levarem
            answer = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            message = json.load(exc).get("error")
        except (ValueError, OSError):
            message = None
        return "ERRO: " + str(message or f"o cockpit recusou o pedido (HTTP {exc.code}); nada foi delegado."), True
    except (urllib.error.URLError, OSError, ValueError):
        return "ERRO: o cockpit não respondeu; nada foi delegado.", True
    text = answer.get("text") if isinstance(answer, dict) else None
    if not isinstance(text, str):
        return "ERRO: resposta estranha do cockpit; nada foi delegado.", True
    return text, not answer.get("ok", True)


def handle(message):
    """Resposta JSON-RPC a uma mensagem (None = notificação, sem resposta)."""
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "cockpit-delegate", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        params = message.get("params") or {}
        if params.get("name") != "delegar":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "ferramenta desconhecida"}}
        text, failed = call_cockpit(params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}]}
        if failed:
            result["isError"] = True
    else:
        result = {}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for stream in (sys.stdin, sys.stdout):  # o console do Windows não é UTF-8 por padrão
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = handle(message) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
