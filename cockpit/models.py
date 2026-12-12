"""Níveis de modelo por backend (Épico 10) e a medição deles (Story 10.1).

`config/models.json` (no git): `{backend: {simples|dia|parrudo|inteligente: {model, effort, label}}}`.
O ⚙ global (`backends.json`) continua dono do modelo PADRÃO de cada backend; a tabela só diz
quais modelos cada nível pode escolher. FCC / Claude Code FCC ficam de fora (sem troca).

`python -m cockpit models --probe [backend|all]` mede, para cada modelo da tabela, 1 chamada real
curta (responde?) e 1 chamada com 1 ferramenta (chama certo?), com tempo e tokens, e grava
`data/models-probe.json`:

    {"date": "AAAA-MM-DD", "generated_at": ..., "backends": {backend: {nivel: {model, effort, label, ok,
      why, permanent, ms, tokens_in, tokens_out, tool_ok, tool_why, tool_ms, answered_by, cost_usd, checked_at}}},
     "switch": {...}}

Claude Code e Codex são medidos pela própria CLI (`--model` / `-m`, `model_reasoning_effort`), numa
pasta temporária, com MCP e hooks desligados (nada vai para o ai-memory). Os HTTP vão por
`ai_fallback.chat.chat_route`; os tetos diários do app (`daily_*`) NÃO entram na medição (ela não
pode ser barrada pelo contador do próprio cockpit; o limite que vale é o do provedor).
`--switch` mede a troca de modelo no meio da conversa (`--resume` + `--model`; `exec resume -m`).
"""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from . import backends as backends_mod
from . import cli_backends, keys, paths
from .config import load_config

TIERS = ("simples", "dia", "parrudo", "inteligente")
PROBE_FILE = "models-probe.json"
MODELS_FILE = "models.json"
EFFORT_BACKENDS = ("codex", "api")   # só estes aceitam esforço de raciocínio por chat

PLAIN_PROMPT = "Reply with exactly OK."
TOOL_PROMPT = ("Use the tool ler_arquivo to read the file notas.txt. "
               "Call the tool now; do not answer before calling it.")
TOOL_NAME = "ler_arquivo"
TOOL_SPEC = {"name": TOOL_NAME,
             "description": "Reads a text file of the project and returns its content.",
             "parameters": {"type": "object",
                            "properties": {"caminho": {"type": "string", "description": "path of the file"}},
                            "required": ["caminho"]}}
SECRET = "kiwi-7391"
NOTES = f"{SECRET}\nmaca\nuva\n"
CLI_TOOL_PROMPT = "Read the file notas.txt in the current folder and reply with only its first line."
CLI_TIMEOUT = 240

# tetos de saída da medição: raciocínio gasta token pensando, então o "OK" precisa de folga; o
# pago fica curto (centavos)
PLAIN_MAX_OUTPUT = {"anthropic": 32, "api": 256}
TOOL_MAX_OUTPUT = {"anthropic": 128, "api": 512}
FREE_MAX_OUTPUT = 512
PAID_EFFORT = "low"
HTTP_TIMEOUT = 60          # prazo de cada chamada da medição (o padrão da camada é 120 s)
RETRY_PAUSE = 15           # 1 nova tentativa, depois desta pausa, só nas falhas que costumam passar sozinhas
TRANSIENT = ("429", "502", "503", "529", "rede ou tempo esgotado")

SKIP_NO_TOOLS = "sem ferramenta neste backend"
_REASON_TEXT = {
    "chat_daily_budget": "teto diário do app esgotado",
    "chat_key_missing": "sem chave",
    "chat_key_invalid": "chave inválida",
    "anthropic_key_invalid": "chave inválida",
    "anthropic_credit": "sem crédito",
    "chat_network": "rede ou tempo esgotado",
    "paid_network": "rede ou tempo esgotado",
    "anthropic_network": "rede ou tempo esgotado",
    "paid_model_without_token_budget": "modelo fora dos grupos de tokens do ai_fallback (a camada recusa antes de gastar)",
    "chat_incomplete": "resposta incompleta (sem texto)",
    "chat_bad_response": "resposta ilegível",
    "quota": "sem cota",
    "provider_unavailable": "provedor indisponível",
}
_HTTP_TEXT = {
    "400": "400 pedido recusado pelo provedor", "401": "401 chave recusada", "402": "402 sem crédito/cota",
    "403": "403 acesso negado", "404": "404 modelo não encontrado para esta conta", "408": "408 tempo esgotado",
    "413": "413 pedido grande demais", "429": "429 sem cota (ou limite de uso)",
    "500": "500 erro do provedor", "502": "502 provedor fora", "503": "503 provedor sobrecarregado (demanda alta)",
    "529": "529 provedor sobrecarregado",
}


# ---------------------------------------------------------------- tabela

class ModelsError(ValueError):
    """`config/models.json` ilegível ou fora do formato."""


def models_path():
    return paths.config_dir() / MODELS_FILE


def probe_path():
    return paths.data_dir() / PROBE_FILE


def load_models(path=None):
    """{backend: {nivel: {model, effort, label}}} validado. ModelsError se o arquivo estiver errado."""
    path = Path(path) if path else models_path()
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except OSError as exc:
        raise ModelsError(f"{path}: não foi possível ler ({exc.strerror or exc})") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelsError(f"{path}: JSON inválido ({exc})") from exc
    if not isinstance(data, dict):
        raise ModelsError(f"{path}: a raiz deve ser um objeto")
    for bid, tiers in data.items():
        if not isinstance(tiers, dict) or not tiers:
            raise ModelsError(f"{path}: '{bid}' deve ser um objeto com níveis")
        for tier, entry in tiers.items():
            if tier not in TIERS:
                raise ModelsError(f"{path}: '{bid}': nível desconhecido '{tier}' (use {', '.join(TIERS)})")
            if not isinstance(entry, dict) or not isinstance(entry.get("model"), str) or not entry["model"].strip():
                raise ModelsError(f"{path}: '{bid}.{tier}': falta 'model'")
            if not isinstance(entry.get("label"), str) or not entry["label"].strip():
                raise ModelsError(f"{path}: '{bid}.{tier}': falta 'label'")
            if entry.get("effort") is not None and not isinstance(entry["effort"], str):
                raise ModelsError(f"{path}: '{bid}.{tier}': 'effort' deve ser texto ou null")
    return data


def ordered_tiers(tiers):
    return [t for t in TIERS if t in tiers]


# ---------------------------------------------------------------- nível -> modelo (Story 10.2)

def _load_quiet(models=None, probe=None):
    """(tabela, medição) para as telas e a cadeia: tabela ilegível = {} (o chat usa o padrão do ⚙, nada
    quebra); medição ausente = {}."""
    if models is None:
        try:
            models = load_models()
        except ModelsError:
            models = {}
    if probe is None:
        probe = load_probe()
    return models, probe


def _probe_record(probe, bid, tier, entry):
    """A medição deste nível, ou None: sem registro ou medida para OUTRO modelo (a tabela mudou depois)."""
    rec = ((probe.get("backends") or {}).get(bid) or {}).get(tier) if isinstance(probe, dict) else None
    if not isinstance(rec, dict) or rec.get("model") != entry["model"] or rec.get("effort") != entry.get("effort"):
        return None
    return rec


def tier_options(bid, models=None, probe=None):
    """Os níveis do backend para a tela e o `GET /api/models`, na ordem simples → inteligente:
    `{tier, model, effort, label, ok, why, permanent, checked_at, selectable}`.

    `ok` = resultado da medição da 10.1 (`None` = não medido). Só falha PERMANENTE (modelo que não
    existe, sem cota grátis, fora dos grupos de gasto) deixa o nível cinza e não selecionável; falha
    passageira (teto do dia, 503, limite do provedor) segue selecionável com o motivo à vista.
    Backend fora da tabela (FCC) = []."""
    models, probe = _load_quiet(models, probe)
    tiers = models.get(bid) or {}
    out = []
    for tier in ordered_tiers(tiers):
        entry = tiers[tier]
        rec = _probe_record(probe, bid, tier, entry)
        ok = rec.get("ok") if rec else None
        permanent = bool(rec and ok is False and rec.get("permanent") is True)
        out.append({"tier": tier, "model": entry["model"], "effort": entry.get("effort"), "label": entry["label"],
                    "ok": ok if isinstance(ok, bool) else None,
                    "why": (rec.get("why") or None) if rec and ok is False else None,
                    "permanent": permanent if rec and ok is False else None,
                    "checked_at": rec.get("checked_at") if rec else None,
                    "selectable": not permanent})
    return out


def all_tier_options(models=None, probe=None):
    """`{backend: [tier_options]}` de toda a tabela (o corpo de `GET /api/models`)."""
    models, probe = _load_quiet(models, probe)
    return {bid: tier_options(bid, models, probe) for bid in models}


def resolve_tier(bid, tier, effort=None, models=None, probe=None):
    """O que o backend `bid` usa para o nível `tier` do chat: `{tier, model, effort, label, asked, stepped}` ou
    `None` (= usa o padrão do ⚙: sem nível, nível desconhecido, backend sem tabela, ou nada utilizável).

    Regra da decisão 5.2 (fallback leva o nível junto): se o backend não tem o nível pedido, ou o modelo
    dele está cinza (falha permanente da 10.1), usa o mais próximo ABAIXO (inteligente → parrudo → dia →
    simples); `stepped` diz que desceu e `asked` guarda o nível pedido. Falha passageira ainda vale (a
    chamada pode falhar e a cadeia segue, como sempre). `effort` do chat vence o do nível, mas só no
    Codex e na OpenAI (`EFFORT_BACKENDS`); nos outros é ignorado."""
    if tier not in TIERS:
        return None
    options = {o["tier"]: o for o in tier_options(bid, models, probe)}
    for candidate in reversed(TIERS[:TIERS.index(tier) + 1]):
        option = options.get(candidate)
        if option is not None and option["selectable"]:
            return {"tier": candidate, "model": option["model"],
                    "effort": effort if bid in EFFORT_BACKENDS and isinstance(effort, str) and effort else option["effort"],
                    "label": option["label"], "asked": tier, "stepped": candidate != tier}
    return None


# ---------------------------------------------------------------- utilidades

def _now():
    return datetime.now().astimezone()


def _stamp(moment=None):
    return (moment or _now()).isoformat(timespec="seconds")


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def describe_failure(exc):
    """Motivo curto em português; nunca carrega chave nem corpo cru."""
    text = keys.mask_secrets(str(exc))
    if isinstance(exc, backends_mod.Unavailable):
        match = re.fullmatch(r"(?:chat|paid|anthropic)_http_(\d{3})", text)
        if match:
            return _HTTP_TEXT.get(match.group(1), f"HTTP {match.group(1)}")
        return _REASON_TEXT.get(text, text)
    match = re.search(r"HTTP (\d{3})", text)
    if match:
        return _HTTP_TEXT.get(match.group(1), f"HTTP {match.group(1)}") + " (configuração)"
    return f"{type(exc).__name__}: {text[:200]}"


def _retry_delay(body):
    """Segundos de "retry in 4h6m44.03s" do corpo do erro do Gemini, ou None."""
    match = re.search(r"retry in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", body or "")
    if not match or not any(match.groups()):
        return None
    hours, minutes, seconds = (float(g) if g else 0.0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def classify_failure(exc, body=None, now=None):
    """(motivo, permanente). `body` = corpo do erro HTTP (texto) quando a camada o escondeu.

    Permanente = não adianta esperar (modelo inexistente ou não habilitado na conta, cota grátis
    zero, chave recusada, modelo fora do orçamento do ai_fallback). Passageira = teto do dia ou do
    minuto com limite > 0, demanda alta, limite a montante, rede e tempo esgotado."""
    text = keys.mask_secrets(str(exc))
    if isinstance(exc, backends_mod.Unavailable) and text == "paid_model_without_token_budget":
        return "fora dos grupos de gasto do ai_fallback (decisão dele)", True
    match = re.fullmatch(r"(?:chat|paid|anthropic)_http_(\d{3})", text) if isinstance(exc, backends_mod.Unavailable)         else None
    if match is None and not isinstance(exc, backends_mod.Unavailable):
        match = re.search(r"HTTP (\d{3})", text)
    code = match.group(1) if match else None
    body = body or ""
    if code == "429":
        if re.search(r"limit: 0\b", body):
            return "sem cota grátis (limite 0)", True
        daily = re.search(r"limit: (\d+)[^\n]*?per day", body)
        if daily:
            delay = _retry_delay(body)
            back = (f" — volta ~{(( now or _now()) + timedelta(seconds=delay)).strftime('%H:%M')}"
                    if delay is not None else "")
            return f"teto diário do plano grátis ({daily.group(1)}/dia){back}", False
        if re.search(r"per minute", body):
            return "teto por minuto do plano grátis (passageiro)", False
        if "rate-limited upstream" in body:
            return "limite temporário do provedor a montante", False
        return "429 limite de uso (motivo não lido; passageiro)", False
    if code in ("401", "403"):
        return _HTTP_TEXT[code], True
    if code == "404":
        return _HTTP_TEXT[code], True
    if code is not None and code != "400":
        return describe_failure(exc), False
    return describe_failure(exc), code == "400"


def _error_body(backend, entry):
    """Corpo do erro de 1 chamada direta mínima (a camada `chat_route` não o devolve). Texto, sem chave;
    "" se não deu para ler. Só se pede depois de um 429, que não gasta cota."""
    base = backend.cfg.get("base_url")
    if not base:
        return ""
    body = json.dumps({"model": entry["model"], "messages": [{"role": "user", "content": PLAIN_PROMPT}],
                       "max_tokens": 16}).encode("utf-8")
    key = keys.read_key(backend.id, backend.cfg.get("key_file"))
    request = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30):
            return ""
    except urllib.error.HTTPError as exc:
        return keys.mask_secrets(exc.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return ""


def _is_ok_text(text):
    return re.search(r"\bok\b", text or "", re.I) is not None


def _record(entry):
    return {"model": entry["model"], "effort": entry.get("effort"), "label": entry["label"],
            "ok": False, "why": None, "permanent": None, "ms": None, "tokens_in": None, "tokens_out": None,
            "tool_ok": None, "tool_why": None, "tool_ms": None, "answered_by": None,
            "cost_usd": None, "checked_at": None}


# ---------------------------------------------------------------- HTTP

def _http_kwargs(backend, entry, max_output):
    kwargs = {"model": entry["model"], "system": None,
              "key": keys.read_key(backend.id, backend.cfg.get("key_file")),
              "max_output_tokens": max_output, "timeout": HTTP_TIMEOUT}
    for name, value in backend._route_kwargs().items():
        if name not in ("daily_tokens", "daily_requests"):   # a medição não passa pelo contador do app
            kwargs[name] = value
    if backend.id == "api":
        kwargs["effort"] = entry.get("effort") or PAID_EFFORT
    return kwargs


def _call_with_retry(route, *args, **kwargs):
    """(resultado, tentativas, ms da chamada que valeu). Uma falha passageira (429 de minuto, 503 de
    demanda, rede) ganha 1 nova tentativa; o mesmo erro de novo é o resultado medido."""
    started = time.monotonic()
    try:
        result = route(*args, **kwargs)
        return result, 1, round((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001
        if not any(describe_failure(exc).startswith(mark) for mark in TRANSIENT):
            raise
    time.sleep(RETRY_PAUSE)
    started = time.monotonic()
    try:
        result = route(*args, **kwargs)
        return result, 2, round((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001
        exc.attempts = 2
        raise


def _probe_http(backend, bid, tier, entry, route):
    rec = _record(entry)
    rec["checked_at"] = _stamp()
    started = time.monotonic()
    try:
        plain, attempts, plain_ms = _call_with_retry(
            route, bid, [{"role": "user", "content": PLAIN_PROMPT}],
            **_http_kwargs(backend, entry, PLAIN_MAX_OUTPUT.get(bid, FREE_MAX_OUTPUT)))
    except Exception as exc:  # noqa: BLE001 - a falha É o resultado medido
        rec["ms"] = round((time.monotonic() - started) * 1000)
        text = describe_failure(exc)
        body = _error_body(backend, entry) if text.startswith("429") else None
        rec["why"], rec["permanent"] = classify_failure(exc, body)
        return rec
    rec["ms"] = plain_ms
    usage = plain.get("usage") or {}
    rec["tokens_in"], rec["tokens_out"] = _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))
    rec["answered_by"] = plain.get("model")
    if not _is_ok_text(plain.get("text")):
        rec["why"] = f"resposta inesperada ({len((plain.get('text') or ''))} caracteres)"
        rec["permanent"] = False
        return rec
    rec["ok"] = True
    if not backend.tools:
        rec["tool_why"] = SKIP_NO_TOOLS
        return rec
    started = time.monotonic()
    try:
        result, _attempts, tool_ms = _call_with_retry(
            route, bid, [{"role": "user", "content": TOOL_PROMPT}], tools=[TOOL_SPEC],
            **_http_kwargs(backend, entry, TOOL_MAX_OUTPUT.get(bid, FREE_MAX_OUTPUT)))
    except Exception as exc:  # noqa: BLE001
        rec["tool_ms"] = round((time.monotonic() - started) * 1000)
        rec["tool_ok"] = False
        rec["tool_why"] = describe_failure(exc)
        return rec
    rec["tool_ms"] = tool_ms
    calls = result.get("tool_calls") or []
    right = [c for c in calls if c.get("name") == TOOL_NAME and not c.get("error")
             and isinstance(c.get("arguments"), dict) and "notas" in str(c["arguments"].get("caminho", ""))]
    rec["tool_ok"] = bool(right)
    if not right:
        rec["tool_why"] = ("não chamou a ferramenta" if not calls
                           else f"chamou errado: {[c.get('name') for c in calls]}")
    return rec


# ---------------------------------------------------------------- CLI

def _probe_command(command):
    """Receita de produção do `ai_fallback.runtime.claude`: sem MCP (--strict-mcp-config já vem) e
    sem hooks (nada de sessão no ai-memory)."""
    def wrapped(self, chat, system=None, approval=None):
        cmd = command(self, chat, system, approval)
        at = cmd.index("-p") + 1
        return cmd[:at] + ["--settings", '{"disableAllHooks": true}'] + cmd[at:]
    return wrapped


class _ProbeClaude(cli_backends.ClaudeCodeBackend):
    records_quota = False   # a medição não grava o arquivo de cota

    command = _probe_command(cli_backends.ClaudeCodeBackend.command)

    def timeout(self):
        return CLI_TIMEOUT


class _ProbeClaudeNoSession(_ProbeClaude):
    def command(self, chat, system=None, approval=None):
        cmd = super().command(chat, system, approval)
        return cmd + ["--no-session-persistence"]


class _ProbeCodex(cli_backends.CodexBackend):
    def timeout(self):
        return CLI_TIMEOUT

    def command(self, chat, system=None):
        cmd = super().command(chat, system)
        out, skip = [], False
        for index, part in enumerate(cmd):   # sem a confiança dos hooks do dono: nada vai ao ai-memory
            if skip:
                skip = False
                continue
            if part == "-c" and index + 1 < len(cmd) and cmd[index + 1].startswith("hooks.state="):
                skip = True
                continue
            out.append(part)
        return out


def _cli_backend(bid, cfg, entry, switch=False):
    cfg = dict(cfg, model=entry["model"], timeout_seconds=CLI_TIMEOUT, memory_mcp=False)
    if bid == "claude_code":
        return (_ProbeClaude if switch else _ProbeClaudeNoSession)(bid, cfg)
    if bid == "codex":
        if entry.get("effort"):
            cfg["reasoning_effort"] = entry["effort"]
        else:
            cfg.pop("reasoning_effort", None)
        return _ProbeCodex(bid, cfg)
    raise ValueError(f"backend de CLI sem medição: {bid}")


def _cli_call(backend, chat, prompt):
    """{text, ms, usage, tools, model, session} de 1 chamada da CLI; levanta o que a CLI levantar."""
    started = time.monotonic()
    tools, done = [], None
    for event in backend.send(chat, prompt):
        if event["type"] == "tool":
            tools.append(event)
        elif event["type"] == "done":
            done = event
    if done is None:
        raise RuntimeError("a CLI terminou sem resposta")
    return {"text": done["text"], "ms": round((time.monotonic() - started) * 1000),
            "usage": done.get("usage") or {}, "tools": tools, "model": done.get("model"),
            "session": next(iter((done.get("cli_session") or {}).values()), None)}


def _probe_cli(cfg, bid, tier, entry):
    rec = _record(entry)
    rec["checked_at"] = _stamp()
    backend = _cli_backend(bid, cfg, entry)
    ok, reason = backend.available()
    if not ok:
        rec["why"] = reason
        rec["permanent"] = False
        return rec
    with tempfile.TemporaryDirectory(prefix="cockpit-models-") as folder:
        Path(folder, "notas.txt").write_bytes(NOTES.encode("utf-8"))
        chat = {"id": "probe-models", "project_dir": str(Path(folder).resolve()), "mode": "read", "cli_session": {}}
        try:
            plain = _cli_call(backend, chat, PLAIN_PROMPT)
        except Exception as exc:  # noqa: BLE001
            rec["why"], rec["permanent"] = classify_failure(exc)
            return rec
        rec["ms"] = plain["ms"]
        rec["tokens_in"] = _int(plain["usage"].get("input_tokens"))
        rec["tokens_out"] = _int(plain["usage"].get("output_tokens"))
        rec["cost_usd"] = plain["usage"].get("list_cost_usd")
        rec["answered_by"] = plain["model"]
        if bid == "codex" and plain["session"]:   # o Codex não diz o modelo no stream: vale o que a sessão gravou
            used = codex_session_models(plain["session"])
            rec["answered_by"] = used[-1] if used else None
        if not _is_ok_text(plain["text"]):
            rec["why"] = f"resposta inesperada ({len(plain['text'])} caracteres)"
            rec["permanent"] = False
            return rec
        rec["ok"] = True
        chat["cli_session"] = {}
        try:
            result = _cli_call(backend, chat, CLI_TOOL_PROMPT)
        except Exception as exc:  # noqa: BLE001
            rec["tool_ok"] = False
            rec["tool_why"] = describe_failure(exc)
            return rec
    rec["tool_ms"] = result["ms"]
    used = bool(result["tools"])
    read_it = SECRET in result["text"]
    rec["tool_ok"] = used and read_it
    if not used:
        rec["tool_why"] = "não usou ferramenta"
    elif not read_it:
        rec["tool_why"] = "usou ferramenta mas a resposta não traz o conteúdo do arquivo"
    return rec


# ---------------------------------------------------------------- orquestração

def probe_backend(bid, config, models, route=None, on_result=None):
    """{nivel: registro} de um backend. `route` troca o `chat_route` (testes). Nunca levanta por falha do modelo."""
    backend_map = backends_mod.load_backends(config)
    if bid not in models:
        raise ValueError(f"backend sem níveis em config/models.json: {bid}")
    if bid not in backend_map:
        raise ValueError(f"backend desconhecido: {bid}")
    backend = backend_map[bid]
    route = route or backends_mod.layer.chat_route
    out = {}
    for tier in ordered_tiers(models[bid]):
        entry = models[bid][tier]
        if not backend.enabled:
            rec = _record(entry)
            rec["why"] = "backend desligado"
            rec["permanent"] = True
            rec["checked_at"] = _stamp()
        elif backend.kind == "cli":
            rec = _probe_cli(config["backends"][bid], bid, tier, entry)
        elif not keys.describe_key(bid, backend.cfg)["configured"]:
            rec = _record(entry)
            rec["why"] = "sem chave"
            rec["permanent"] = True
            rec["checked_at"] = _stamp()
        else:
            rec = _probe_http(backend, bid, tier, entry, route)
        out[tier] = rec
        if on_result:
            on_result(bid, tier, rec)
    return out


def load_probe(path=None):
    path = Path(path) if path else probe_path()
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_probe(data, path=None):
    path = Path(path) if path else probe_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def run_probe(target, config=None, models=None, route=None, on_result=None, path=None):
    """Mede `target` (id de backend ou "all") e MESCLA no `data/models-probe.json` (medir 1 backend
    não apaga a medição dos outros). Devolve o dicionário gravado."""
    config = config or load_config()
    models = models or load_models()
    ids = list(models) if target == "all" else [target]
    for bid in ids:
        if bid not in models:
            raise ValueError(f"backend sem níveis em config/models.json: {bid}; com níveis: "
                             + ", ".join(models))
    data = load_probe(path)
    backends_block = data.get("backends") if isinstance(data.get("backends"), dict) else {}
    for bid in ids:
        backends_block[bid] = probe_backend(bid, config, models, route=route, on_result=on_result)
    moment = _now()
    data = dict(data, date=moment.strftime("%Y-%m-%d"), generated_at=_stamp(moment), backends=backends_block)
    save_probe(data, path)
    return data


# ---------------------------------------------------------------- troca de modelo no meio

SWITCH_REMEMBER = "Remember this secret word: ABACAXI-42. Reply with exactly OK."
SWITCH_ASK = "What was the secret word I told you before? Reply with only the word."
SWITCH_WORD = "ABACAXI-42"


def codex_session_models(thread_id, home=None):
    """Modelos gravados no arquivo da sessão do Codex (`turn_context`), em ordem; [] se não achar."""
    base = Path(home) if home else Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    found = []
    try:
        for path in (base / "sessions").rglob(f"*{thread_id}*.jsonl"):
            for line in path.read_bytes().decode("utf-8", "replace").splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                payload = item.get("payload") if isinstance(item, dict) else None
                if isinstance(item, dict) and item.get("type") == "turn_context" and isinstance(payload, dict):
                    if isinstance(payload.get("model"), str):
                        found.append(payload["model"])
    except OSError:
        return []
    return found


def probe_switch(bid, config, first, second):
    """A conversa continua depois de trocar de modelo? `first`/`second` = entradas {model, effort, label}.
    Devolve {first, second, remembered, ...} com o que a CLI de fato respondeu."""
    result = {"first": first["model"], "second": second["model"], "remembered": None, "why": None,
              "checked_at": _stamp()}
    backend1 = _cli_backend(bid, config["backends"][bid], first, switch=True)
    ok, reason = backend1.available()
    if not ok:
        result["why"] = reason
        return result
    with tempfile.TemporaryDirectory(prefix="cockpit-switch-") as folder:
        chat = {"id": "probe-switch", "project_dir": str(Path(folder).resolve()), "mode": "read", "cli_session": {}}
        try:
            one = _cli_call(backend1, chat, SWITCH_REMEMBER)
            result["session_1"] = one["session"]
            result["model_1"] = one["model"]
            chat["cli_session"] = {backend1.session_key: one["session"]}
            backend2 = _cli_backend(bid, config["backends"][bid], second, switch=True)
            two = _cli_call(backend2, chat, SWITCH_ASK)
        except Exception as exc:  # noqa: BLE001 - a recusa da CLI É o resultado
            result["why"] = describe_failure(exc)
            result["remembered"] = False
            return result
    result.update(session_2=two["session"], model_2=two["model"], answer=two["text"].strip()[:80],
                  remembered=SWITCH_WORD.lower() in two["text"].lower(),
                  same_session=bool(one["session"]) and one["session"] == two["session"])
    if bid == "codex" and one["session"]:
        result["codex_session_models"] = codex_session_models(one["session"])
    return result


def run_switch(config=None, models=None, path=None):
    """Mede a troca de modelo no Claude Code e no Codex; grava em `switch` do `models-probe.json`."""
    config = config or load_config()
    models = models or load_models()
    out = {}
    for bid, (a, b) in {"claude_code": ("simples", "dia"), "codex": ("simples", "dia")}.items():
        if bid in models and a in models[bid] and b in models[bid]:
            out[bid] = probe_switch(bid, config, models[bid][a], models[bid][b])
    data = load_probe(path)
    data["switch"] = out
    data.setdefault("date", _now().strftime("%Y-%m-%d"))
    save_probe(data, path)
    return out


# ---------------------------------------------------------------- saída

def format_table(data):
    """Tabela de texto do resultado (backend × nível)."""
    lines = []
    for bid, tiers in (data.get("backends") or {}).items():
        for tier in ordered_tiers(tiers):
            rec = tiers[tier]
            effort = f" [{rec['effort']}]" if rec.get("effort") else ""
            state = "OK  " if rec["ok"] else "FAIL"
            tool = {True: "tool=sim", False: "tool=NAO", None: "tool=-"}[rec.get("tool_ok")]
            ms = f"{rec['ms']} ms" if rec.get("ms") is not None else "-"
            tokens = (f"{rec['tokens_in']}+{rec['tokens_out']}" if rec.get("tokens_in") is not None else "-")
            why = rec.get("why") or rec.get("tool_why") or ""
            lines.append(f"{bid:<11} {tier:<11} {state} {rec['model']}{effort}  {ms}  tokens={tokens}  "
                         f"{tool}" + (f"  ({why})" if why else ""))
    return "\n".join(lines)


def total_cost(data):
    """Soma do custo de lista informado pelas CLIs (Claude Code); None se nenhuma informou."""
    costs = [rec["cost_usd"] for tiers in (data.get("backends") or {}).values() for rec in tiers.values()
             if isinstance(rec.get("cost_usd"), (int, float))]
    return sum(costs) if costs else None
