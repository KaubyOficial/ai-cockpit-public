"""Ponte MCP (stdio) do "pode editar pedindo" do Claude Code (Story 9.7). Roda como filho do `claude`.

O Claude Code chama a ferramenta `approve` (`--permission-prompt-tool mcp__cockpit_approval__approve`)
com `{tool_name, input, tool_use_id}` sempre que uma ferramenta precisa de permissão (medido no
spike 9.6: formato JSON por linha, resposta em `content[0].text`). Esta ponte NÃO decide nada: repassa
o pedido ao servidor do cockpit (`COCKPIT_APPROVAL_URL`, só 127.0.0.1) com o TOKEN deste pedido
(`COCKPIT_APPROVAL_TOKEN`; vale só enquanto o pedido de chat existe) e fica esperando o clique do dono.
Qualquer falha (servidor fora, token vencido, resposta estranha) NEGA: nunca libera por engano.

Só biblioteca padrão e nenhum import do pacote `cockpit` (roda como `python approval_bridge.py`).
"""
import json
import os
import sys
import urllib.error
import urllib.request

PROTOCOL = "2025-11-25"
TOOL = {"name": "approve", "description": "Pede ao dono, na tela do cockpit, permissão para uma ferramenta.",
        "inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                                                        "tool_use_id": {"type": "string"}},
                        "required": ["tool_name", "input"]}}


def deny(message):
    return {"behavior": "deny", "message": message}


def ask_cockpit(arguments):
    url = os.environ.get("COCKPIT_APPROVAL_URL", "")
    token = os.environ.get("COCKPIT_APPROVAL_TOKEN", "")
    if not url.startswith("http://127.0.0.1:") or not token:
        return deny("O dono não pôde ser consultado (ponte sem endereço do cockpit); ação negada.")
    tool_use_id = arguments.get("tool_use_id")
    body = json.dumps({"tool_name": arguments.get("tool_name"), "input": arguments.get("input") or {},
                       "tool_use_id": tool_use_id}).encode("utf-8")
    request = urllib.request.Request(url.rstrip("/") + "/api/approval/bridge", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "X-Cockpit-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=None) as response:  # espera o tempo que o dono levar
            answer = json.load(response)
    except (urllib.error.URLError, OSError, ValueError):
        return deny("O cockpit não respondeu ao pedido de permissão; ação negada.")
    if answer.get("decision") == "allow":
        return {"behavior": "allow", "updatedInput": arguments.get("input") or {}}
    return deny(str(answer.get("message") or "O dono negou esta ação."))


def handle(message):
    """Resposta JSON-RPC a uma mensagem (None = notificação, sem resposta)."""
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "cockpit-approval", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        params = message.get("params") or {}
        if params.get("name") != "approve":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "ferramenta desconhecida"}}
        decision = ask_cockpit(params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": json.dumps(decision, ensure_ascii=False)}]}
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
