"""`codex app-server` falso (Story 3.3): JSON por linha no stdio, sem o campo "jsonrpc".

Uso: `python fake_codex_appserver.py app-server` (o argumento `app-server` é ignorado).
O comportamento vem de FAKE_APPSERVER_MODE:

    ok        resposta do spike 0.2 §4 (5h 1 %, 7d 73 %, plano plus)
    nulls     primary e secondary null
    secondary só a janela semanal
    reached   semanal em 100 % e rateLimitReachedType preenchido
    notdone   ordinaryUsageAllowed false
    notif     notificações e uma linha que não é JSON antes de cada resposta
    rpcerror  `account/rateLimits/read` responde com `error`
    badshape  `result` sem `rateLimits`
    hang      responde o `initialize` e depois nunca mais (e ignora o fim do stdin)
    initfail  responde o `initialize` com erro

Cada mensagem recebida acrescenta uma linha em FAKE_APPSERVER_LOG: {"pid", "methods"} (os
métodos recebidos até ali; a última linha de cada pid vale). FAKE_APPSERVER_START_DELAY
atrasa o início (segundos).
"""
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_APPSERVER_MODE", "ok")
LOG = os.environ.get("FAKE_APPSERVER_LOG")
START_DELAY = os.environ.get("FAKE_APPSERVER_START_DELAY")


def emit(obj):
    sys.stdout.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
    sys.stdout.flush()


def limits():
    primary = {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": 1794193169}
    secondary = {"usedPercent": 73, "windowDurationMins": 10080, "resetsAt": 1794535597}
    reached = None
    if MODE == "nulls":
        primary = secondary = None
    elif MODE == "secondary":
        primary = None
    elif MODE == "reached":
        secondary["usedPercent"] = 100
        reached = "weekly"
    body = {"limitId": "codex", "limitName": None, "normalModelSlug": None,
            "primary": primary, "secondary": secondary,
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
            "individualLimit": None, "spendControlReached": False,
            "planType": "plus", "rateLimitReachedType": reached,
            "accountId": "SEGREDO-ACCOUNT-ID"}
    return {"ordinaryUsageAllowed": MODE != "notdone", "rateLimits": body,
            "rateLimitsByLimitId": {"codex": body},
            "rateLimitResetCredits": {"availableCount": 2, "credits": [
                {"id": "SEGREDO-CREDITO", "resetType": "codexRateLimits", "status": "available"}]},
            "rateLimitUpsell": None}


def record(methods):
    if LOG:
        with open(LOG, "ab") as handle:
            handle.write((json.dumps({"pid": os.getpid(), "methods": methods}) + "\n").encode())


def main():
    if START_DELAY:
        time.sleep(float(START_DELAY))
    methods = []
    record(methods)
    for raw in sys.stdin.buffer:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        method = msg.get("method")
        methods.append(method)
        record(methods)
        if MODE == "notif":
            emit({"method": "account/rateLimits/updated", "params": {"x": 1}})
            emit("ruído que não é JSON")
        if method == "initialize":
            if MODE == "initfail":
                emit({"id": msg["id"], "error": {"code": -32000, "message": "nope"}})
            else:
                emit({"id": msg["id"], "result": {"userAgent": "fake/0.0", "codexHome": "X"}})
        elif method == "account/rateLimits/read":
            if MODE == "hang":
                while True:
                    time.sleep(60)
            elif MODE == "rpcerror":
                emit({"id": msg["id"], "error": {"code": -32603, "message": "boom"}})
            elif MODE == "badshape":
                emit({"id": msg["id"], "result": {"outro": 1}})
            else:
                emit({"id": msg["id"], "result": limits()})


if __name__ == "__main__":
    main()
