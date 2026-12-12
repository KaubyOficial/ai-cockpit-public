"""Local fallback for bounded text/vision jobs; no external actions are replayed.

Order for every project: Claude API → Claude CLI → Codex → OpenAI API →
Gemini/Groq. See routes(). Only stdlib (no pip needed). State is kept in SQLite, including quota cooldowns
and conservative paid reservations. Prompts and secrets never enter telemetry.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

MODELS = {
    "haiku": ("gpt-5.6-luna", "medium"),
    "sonnet": ("gpt-5.6-terra", "high"),
    "opus": ("gpt-5.6-sol", "high"),
    "fable": ("gpt-6-astra", "high"),
}
# Exact membership transcribed from the user's two screenshots. Membership does
# not enable retired models or silently change the agent mapping above.
TOKEN_GROUPS = {
    "group1": (2_100_000, frozenset("""
        gpt-5.6-terra gpt-5.6-luna gpt-5.4-mini-2026-03-17 gpt-5.4-nano-2026-03-17
        gpt-5.1-codex-mini gpt-5-mini-2025-08-07 gpt-5-nano-2025-08-07
        gpt-4.1-mini-2025-04-14 gpt-4.1-nano-2025-04-14 gpt-4o-mini-2024-07-18
        o4-mini-2025-04-16 o1-mini-2024-09-12 codex-mini-latest
    """.split())),
    "group2": (220_000, frozenset("""
        gpt-5.6-sol gpt-5.5-2026-04-23 gpt-5.4-2026-03-05 gpt-5.2-2025-12-11
        gpt-5.1-2025-11-13 gpt-5.1-codex gpt-5-codex gpt-5-2025-08-07
        gpt-5-chat-latest gpt-4.5-preview-2025-02-27 gpt-4.1-2025-04-14
        gpt-4o-2024-05-13 gpt-4o-2024-08-06 gpt-4o-2024-11-20
        o3-2025-04-16 o1-preview-2024-09-12 o1-2024-12-17
    """.split())),
}
ROOT = Path(__file__).resolve().parent
KEY_FILE = Path.home() / ".secrets" / "openai-fallback.key"

# Route 1 (default order for every project): Claude API before
# the Claude CLI subscription. Same family the CLI runs for --model haiku/sonnet/opus/
# fable. Paid per token, no daily cap; usage is logged in token_ledger.
ANTHROPIC_KEY_FILE = Path.home() / ".secrets" / "anthropic-fallback.key"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODELS = {
    "haiku": ("claude-haiku-5-5", "medium"),
    "sonnet": ("claude-sonnet-5-5", "high"),
    "opus": ("claude-opus-5-5", "high"),
    "fable": ("claude-fable-5-1", "high"),
}
# Models that accept the server-side refusal fallback ("default" form).
REFUSAL_FALLBACK_MODELS = frozenset({"claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1"})


class Unavailable(RuntimeError):
    """Only availability failures can advance to another provider."""


def tier_family(tier, inherited="sonnet"):
    """haiku/sonnet/opus/fable for a tier name, a model id or an agent's `model:`."""
    value = inherited if tier == "inherit" else tier
    for name in MODELS:
        if re.search(r"(?:^|-)" + name + r"(?:-|$)", value.lower()):
            return name
    raise ValueError(f"Nível de agente sem mapeamento: {value}")


def tier_model(tier, inherited="sonnet"):
    return MODELS[tier_family(tier, inherited)]


# Weekly / 5-hour window messages of the Claude CLI. The
# CLI exited 1 with the weekly limit in words the generic pattern missed, so the chain
# stopped instead of falling back. Kept narrow: limit word near a window word.
_WINDOW_LIMIT = re.compile(
    r"\b(?:weekly|week|7[- ]?day|five[- ]?hour|5[- ]?hour)\b.{0,100}\b(?:limit|quota|usage)\b|"
    r"\b(?:limit|quota|usage)\b.{0,100}\b(?:weekly|week|7[- ]?day|five[- ]?hour|5[- ]?hour)\b",
    re.I | re.S)
# A zero-exit reply that is only the CLI's limit notice. Anchored at the start, so a
# real answer that merely talks about a "weekly limit" is never taken for one.
_CLI_LIMIT_REPLY = re.compile(
    r"^(?:you.ve (?:hit|reached) your (?:[\w-]+ )?limit|usage limit|rate limit|"
    r"(?:weekly|5-hour|five-hour|opus|session) limit reached)", re.I)


def availability_error(text):
    return bool(re.search(
        r"rate.?limit|usage limit|quota|hit your limit|limit reached|limite|cota|too many requests|\b429\b|"
        r"overloaded|temporarily unavailable|timed? out|timeout|não respondeu|"
        r"connection (?:error|reset|refused)|network error|insufficient_quota|"
        r"not logged in|authentication|unauthorized|deslogad|login|"
        r"não achei o programa|not found on PATH|could not find home directory",
        str(text), re.I)) or bool(_WINDOW_LIMIT.search(str(text)))


def checkpointed(identity, directory, run, validate):
    """Cache only validated units; invalid/partial results can never complete a unit."""
    directory = Path(directory)
    path = directory / (hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json")
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))["answer"]
            validate(raw)
            return raw
        except (ValueError, KeyError, TypeError):
            pass
    raw = run()
    validate(raw)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                     suffix=".tmp", delete=False) as handle:
        json.dump({"answer": raw}, handle, ensure_ascii=False)
        temporary = Path(handle.name)
    os.replace(temporary, path)
    return raw


def _env():
    env = dict(os.environ)
    # Never let a CLI accidentally consume the paid key or send it to a tool.
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
                "GROQ_API_KEY", "GEMINI_API_KEY", "LLM_API_KEY"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    # The global token-saver Read hook answers the 1st whole read of a big file with a deny + map;
    # an unattended `claude -p` may take that as "read refused" and give up (G.008 reviewer, 25/11).
    env["TOKEN_SAVER_OFF"] = "1"
    return env


def _run(args, prompt, cwd, timeout, env=None):
    try:
        cp = subprocess.run(args, input=prompt, cwd=str(cwd), capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=timeout, shell=False, env=env or _env(),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(type(exc).__name__) from None
    output = cp.stdout.strip()
    # Check errors only in failed processes or a short, recognizable error reply.
    if cp.returncode:
        if availability_error(cp.stderr + "\n" + output):
            raise Unavailable("provider_unavailable")
        raise RuntimeError(f"Falha do executor (exit={cp.returncode}); sem fallback por erro desconhecido")
    if _CLI_LIMIT_REPLY.match(output) or re.match(r"^error:.*(?:quota|limit)", output, re.I):
        raise Unavailable("quota")
    return output


# Lean calls (EPIC 34 / story 34.1, D15). `--setting-sources ""` drops CLAUDE.md, the user's
# memory and every settings file; `--system-prompt` swaps the Claude Code default prompt for a
# short, generic one. Measured 26/11 (claude 2.x, haiku, "answer OK"): 34.6k -> 1.8k input tokens.
# OFF unless the caller passes `lean=True` or the env AI_FALLBACK_LEAN is 1/true/yes/on: until the
# per-caller check (docs/broll-harvest/medicoes/34.1-chamadas-enxutas.md) is accepted, the
# command is the one of 05/11, byte for byte.
# ⚠️ NEVER with --agent: project agents live in `.claude/agents`, which is a settings source
# (measured 26/11: `--setting-sources ""` + `--agent seo-yt-de` -> "agent not found"), and an
# agent keeps its OWN system prompt. For an agent call lean changes nothing — hooks, tools and
# MCP are already trimmed above.
LEAN_ENV = "AI_FALLBACK_LEAN"
LEAN_SYSTEM_PROMPT = ("Do exactly what the user message asks and reply only in the format the "
                      "user message asks for, with no preamble.")


def lean_enabled():
    return os.environ.get(LEAN_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def claude(prompt, *, cwd, tier="sonnet", timeout=600, images=(), agent=None, lean=None):
    # --strict-mcp-config with no --mcp-config = no connectors. Without it every call
    # carried all connector tool definitions (measured 05/11: 170k -> 11k tokens per call).
    # --settings {"disableAllHooks": true}: merges with the user settings (effortLevel, env,
    # plugins stay) and turns off ONLY hooks, so the user's global hooks (ai-memory capture,
    # installed for interactive sessions and the AI Cockpit) do not fire in production calls
    # (a PreToolUse hook ran without the flag, 0 times with it).
    cmd = [shutil.which("claude") or "claude", "-p", "--strict-mcp-config",
           "--settings", '{"disableAllHooks": true}',
           "--output-format", "text", "--tools", "Read" if images else ""]
    if agent:
        cmd.extend(["--agent", agent])
    else:
        cmd.extend(["--model", tier])
        if lean_enabled() if lean is None else lean:
            cmd.extend(["--setting-sources", "", "--system-prompt", LEAN_SYSTEM_PROMPT])
    return _run(cmd, prompt, cwd, timeout)


def agent_spec(cwd, name, inherited="sonnet"):
    """(instructions, family) of a project agent."""
    # Resolve only known project agents. Do not turn names into arbitrary paths.
    if not re.fullmatch(r"[\w-]+", name):
        raise ValueError("Nome de agente inválido")
    path = Path(cwd) / ".claude" / "agents" / (name + ".md")
    raw = path.read_text(encoding="utf-8-sig")
    match = re.match(r"---\s*\n(.*?)\n---\s*\n(.*)", raw, re.S)
    if not match:
        raise ValueError(f"Frontmatter ausente no agente {name}")
    header, body = match.groups()
    model = re.search(r"^model:\s*(\S+)", header, re.M)
    tier = model.group(1).strip("\"'") if model else "inherit"
    return body, tier_family(tier, inherited)


def agent_instructions(cwd, name, inherited="sonnet"):
    body, family = agent_spec(cwd, name, inherited)
    return body, MODELS[family]


def _db():
    directory = Path(os.environ.get("AI_FALLBACK_STATE_DIR", str(ROOT / "state")))
    directory.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(directory / "runtime.sqlite3", timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS cooldown(provider TEXT PRIMARY KEY, until REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS paid(day TEXT, reserved REAL)")
    con.execute("""CREATE TABLE IF NOT EXISTS token_ledger(
        id INTEGER PRIMARY KEY, day TEXT NOT NULL, token_group TEXT NOT NULL,
        model TEXT NOT NULL, reserved INTEGER NOT NULL, actual INTEGER,
        input_tokens INTEGER, output_tokens INTEGER)""")
    con.execute("CREATE INDEX IF NOT EXISTS token_day_group ON token_ledger(day,token_group)")
    con.execute("CREATE TABLE IF NOT EXISTS events(ts REAL, provider TEXT, model TEXT, status TEXT, request TEXT)")
    con.commit()
    return con


def _event(con, provider, model, status, request):
    con.execute("INSERT INTO events VALUES(?,?,?,?,?)", (time.time(), provider, model, status, request))
    con.commit()


def token_group(model):
    for group, (limit, members) in TOKEN_GROUPS.items():
        if model in members:
            return group, limit
    raise Unavailable("paid_model_without_token_budget")


def _day():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _reserve(con, model, input_tokens, max_output):
    group, daily = token_group(model)
    if type(input_tokens) is not int or input_tokens < 0 or type(max_output) is not int or max_output <= 0:
        raise ValueError("Contagem de tokens inválida")
    estimate = input_tokens + max_output
    con.execute("BEGIN IMMEDIATE")
    try:
        day = _day()
        # Old dollar reservations cannot be converted reliably to tokens. Never
        # silently grant a fresh allowance over unmeasured usage on migration day.
        legacy = con.execute("SELECT COALESCE(SUM(reserved),0) FROM paid WHERE day=?", (day,)).fetchone()[0]
        if legacy:
            raise Unavailable("paid_legacy_usage_unreconciled")
        total = con.execute("SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM token_ledger WHERE day=? AND token_group=?", (day, group)).fetchone()[0]
        if total + estimate > daily:
            raise Unavailable("paid_daily_token_budget_" + group)
        row = con.execute("INSERT INTO token_ledger(day,token_group,model,reserved) VALUES(?,?,?,?)",
                          (day, group, model, estimate))
        con.commit()
        return row.lastrowid
    except BaseException:
        con.rollback()
        raise


def _settle(con, reservation, usage):
    if not isinstance(usage, dict):
        return  # Unknown billing: retain the full reservation, even after restart.
    inp, out, total = (usage.get(k) for k in ("input_tokens", "output_tokens", "total_tokens"))
    if any(type(n) is not int or n < 0 for n in (inp, out, total)) or total != inp + out:
        return
    # Cached input is included. Reasoning is already part of output_tokens.
    con.execute("UPDATE token_ledger SET actual=?, input_tokens=?, output_tokens=? WHERE id=? AND actual IS NULL",
                (total, inp, out, reservation))
    con.commit()


def token_status(con):
    day = _day()
    result = {"day_utc": day, "legacy_usage_unreconciled": bool(con.execute(
        "SELECT COALESCE(SUM(reserved),0) FROM paid WHERE day=?", (day,)).fetchone()[0]), "groups": {}}
    for group, (limit, _) in TOKEN_GROUPS.items():
        actual, reserved = con.execute("""SELECT COALESCE(SUM(actual),0),
            COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END),0)
            FROM token_ledger WHERE day=? AND token_group=?""", (day, group)).fetchone()
        result["groups"][group] = {"limit": limit, "used": actual, "reserved": reserved,
                                    "remaining": max(0, limit - actual - reserved)}
    return result


def _post_api(endpoint, payload, key, timeout):
    req = urllib.request.Request("https://api.openai.com/v1/" + endpoint,
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429, 500, 502, 503, 504):
            raise Unavailable(f"paid_http_{exc.code}") from None
        raise RuntimeError(f"OpenAI API HTTP {exc.code}; verificar configuração") from None
    except (urllib.error.URLError, TimeoutError):
        raise Unavailable("paid_network") from None


def _api(prompt, model, effort, images, timeout, con):
    token_group(model)  # Fail before reading a key or contacting an unbudgeted model.
    path = Path(os.environ.get("AI_FALLBACK_KEY_FILE", str(KEY_FILE)))
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError:
            raise Unavailable("paid_key_unavailable") from None
        keys = re.findall(r"(?<![\w-])sk-[A-Za-z0-9_-]+", raw)
        if len(keys) != 1:
            raise Unavailable("paid_key_file_ambiguous")
        key = keys[0]
    max_output = int(os.environ.get("AI_FALLBACK_MAX_OUTPUT_TOKENS", "16384"))
    if not 256 <= max_output <= 32768:
        raise ValueError("AI_FALLBACK_MAX_OUTPUT_TOKENS deve estar entre 256 e 32768")
    content = [{"type": "input_text", "text": prompt}]
    for image in images:
        path = Path(image)
        mime = mimetypes.guess_type(path.name)[0]
        if mime not in ("image/png", "image/jpeg", "image/webp"):
            raise ValueError("Formato de imagem não suportado")
        content.append({"type": "input_image", "image_url": "data:" + mime + ";base64," +
                        base64.b64encode(path.read_bytes()).decode("ascii")})
    payload = {"model": model, "reasoning": {"effort": effort}, "store": False,
               "max_output_tokens": max_output,
               "input": [{"role": "user", "content": content}]}
    counted = _post_api("responses/input_tokens", {k: payload[k] for k in ("model", "input", "reasoning")}, key, timeout)
    reservation = _reserve(con, model, counted.get("input_tokens"), max_output)
    data = _post_api("responses", payload, key, timeout)
    _settle(con, reservation, data.get("usage"))
    if data.get("status") != "completed":
        raise RuntimeError("API não concluiu a resposta; resultado parcial descartado")
    return "\n".join(item["text"] for output in data.get("output", [])
                     if output.get("type") == "message"
                     for item in output.get("content", []) if item.get("type") == "output_text")


WINDOWSAPPS = Path(r"C:\Program Files\WindowsApps")


def codex_exe():
    """Path of the Codex CLI. The Microsoft Store app ships it inside a folder whose name
    carries the version, outside PATH (measured 08/11: shutil.which = None, so the Codex
    route was skipped in silence). Order: AI_FALLBACK_CODEX_EXE, PATH, newest Store copy."""
    override = os.environ.get("AI_FALLBACK_CODEX_EXE", "").strip()
    if override:
        return override
    found = shutil.which("codex")
    if found:
        return found
    best = None
    try:
        for folder in WINDOWSAPPS.glob("OpenAI.Codex_*"):
            match = re.match(r"OpenAI\.Codex_(\d+(?:\.\d+)*)_", folder.name)
            exe = folder / "app" / "resources" / "codex.exe"
            if match and exe.is_file():
                version = tuple(int(part) for part in match.group(1).split("."))
                if best is None or version > best[0]:
                    best = (version, exe)
    except OSError:
        pass
    return str(best[1]) if best else "codex"


def _codex(prompt, model, effort, images, cwd, timeout):
    exe = codex_exe()
    env = _env()
    # Explicitly require ChatGPT auth, rather than accidentally billing a saved
    # API login. Keep user's existing auth store; no login/logout mutation.
    with tempfile.TemporaryDirectory(prefix="ai-fallback-") as folder:
        output = Path(folder) / "answer.txt"
        cmd = [exe, "exec", "--ignore-user-config", "--ephemeral", "--json",
               "--skip-git-repo-check", "--sandbox", "read-only",
               "-c", 'forced_login_method="chatgpt"',
               "-c", 'model_provider="openai"',
               # production never fires the user's global hooks (ai-memory capture)
               "-c", "features.hooks=false",
               "-c", 'model_reasoning_effort="' + effort + '"',
               "-m", model, "-o", str(output)]
        for image in images:
            cmd.extend(["-i", str(Path(image).resolve())])
        cmd.append("-")
        _run(cmd, prompt, cwd, timeout, env)
        if not output.exists():
            raise Unavailable("codex_missing_output")
        return output.read_text(encoding="utf-8").strip()


def _anthropic_key():
    path = Path(os.environ.get("ANTHROPIC_FALLBACK_KEY_FILE", str(ANTHROPIC_KEY_FILE)))
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        raise Unavailable("anthropic_key_unavailable") from None
    if not value.startswith("sk-ant-") or re.search(r"\s", value):
        raise Unavailable("anthropic_key_invalid")
    return value


def _anthropic(system, prompt, family, images, timeout, con):
    """Claude API (paid, separate from the CLI subscription). No tools, text only out."""
    key = _anthropic_key()
    override = os.environ.get("ANTHROPIC_FALLBACK_MODEL", "").strip()
    if override and not re.fullmatch(r"claude-[a-z0-9.-]+", override):
        raise ValueError("ANTHROPIC_FALLBACK_MODEL inválido")
    model, effort = (override, None) if override else CLAUDE_MODELS[family]
    max_tokens = int(os.environ.get("AI_FALLBACK_ANTHROPIC_MAX_TOKENS", "32000"))
    if not 1024 <= max_tokens <= 64000:
        raise ValueError("AI_FALLBACK_ANTHROPIC_MAX_TOKENS deve estar entre 1024 e 64000")
    content = []
    for image in images:
        path = Path(image)
        mime = mimetypes.guess_type(path.name)[0]
        if mime not in ("image/png", "image/jpeg", "image/webp"):
            raise ValueError("Formato de imagem não suportado")
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": mime,
            "data": base64.b64encode(path.read_bytes()).decode("ascii")}})
    content.append({"type": "text", "text": prompt})
    payload = {"model": model, "max_tokens": max_tokens, "system": system,
               "messages": [{"role": "user", "content": content}]}
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    if effort:  # current models only; an override keeps the model's own defaults
        payload["output_config"] = {"effort": effort}
    if model in REFUSAL_FALLBACK_MODELS:
        # A classifier decline is re-run server-side on Anthropic's recommended model.
        payload["fallbacks"] = "default"
        headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
    req = urllib.request.Request(ANTHROPIC_URL, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 404, 408, 413, 429, 500, 502, 503, 504, 529):
            raise Unavailable(f"anthropic_http_{exc.code}") from None
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
        except (ValueError, AttributeError, OSError):
            detail = ""
        if re.search(r"credit balance|billing|spend limit|usage limit", detail, re.I):
            raise Unavailable("anthropic_credit") from None
        raise RuntimeError(f"Anthropic API HTTP {exc.code}; verificar configuração") from None
    except (urllib.error.URLError, TimeoutError):
        raise Unavailable("anthropic_network") from None
    usage = data.get("usage") or {}
    parts = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens",
                                    "cache_read_input_tokens", "output_tokens")]
    if all(type(n) is int and n >= 0 for n in (parts[0], parts[3])):
        inp = sum(n for n in parts[:3] if type(n) is int and n >= 0)
        out = parts[3]
        con.execute("INSERT INTO token_ledger(day,token_group,model,reserved,actual,input_tokens,output_tokens)"
                    " VALUES(?,?,?,?,?,?,?)", (_day(), "anthropic", data.get("model") or model,
                                               inp + out, inp + out, inp, out))
        con.commit()
    stop = data.get("stop_reason")
    if stop == "refusal":
        raise Unavailable("anthropic_refusal")
    answer = "".join(part.get("text", "") for part in data.get("content", [])
                     if part.get("type") == "text")
    if stop != "end_turn" or not answer.strip():
        raise Unavailable("anthropic_incomplete")
    return answer


def anthropic_status(con):
    used, calls = con.execute(
        "SELECT COALESCE(SUM(actual),0), COUNT(*) FROM token_ledger WHERE day=? AND token_group='anthropic'",
        (_day(),)).fetchone()
    return {"limit": None, "used": used, "calls": calls,
            "enabled": os.environ.get("AI_FALLBACK_ANTHROPIC", "1") != "0",
            "key_configured": Path(os.environ.get("ANTHROPIC_FALLBACK_KEY_FILE", str(ANTHROPIC_KEY_FILE))).is_file()}


def routes():
    """Fallback order for every project:
    Claude API → Claude CLI → Codex → OpenAI API → Gemini/Groq.
    AI_FALLBACK_FREE_ONLY=1 keeps only the subscriptions (Claude CLI → Codex);
    AI_FALLBACK_ANTHROPIC=0 drops the Claude API route."""
    if os.environ.get("AI_FALLBACK_FREE_ONLY", "0") == "1":
        return ("claude", "codex")
    import sys
    if str(ROOT.parent) not in sys.path:
        sys.path.insert(0, str(ROOT.parent))
    from ai_fallback import extras
    anthropic = ("anthropic",) if os.environ.get("AI_FALLBACK_ANTHROPIC", "1") != "0" else ()
    return (*anthropic, "claude", "codex", "api", *extras.configured())


def complete(prompt, *, cwd, tier="sonnet", agent=None, timeout=600, images=(), primary=None, lean=None):
    """One bounded inference. Caller's existing validator/cache owns the result.

    `lean` (34.1): None = the AI_FALLBACK_LEAN env (default off); True/False forces it for the
    default `claude` route (ignored when the caller passes its own `primary`)."""
    # `lean` only travels when set: a caller/test that swaps `claude` for a stub with the old
    # signature keeps working.
    extra = {} if lean is None else {"lean": lean}
    primary = primary or (lambda: claude(prompt, cwd=cwd, tier=tier, timeout=timeout, images=images,
                                         agent=agent, **extra))
    if os.environ.get("AI_FALLBACK_ENABLED", "1") == "0":
        return primary()
    family = tier_family(tier)
    instructions = ""
    if agent:
        instructions, family = agent_spec(cwd, agent, tier)
    model, effort = MODELS[family]
    guard = ("Execute somente esta tarefa de texto/análise. Não altere arquivos, "
             "não publique e não execute comandos. Devolva somente o resultado solicitado.")
    fallback_prompt = (instructions + "\n\nINPUT:\n" + prompt) if agent else prompt
    fallback_prompt = guard + "\n\n" + fallback_prompt
    request = hashlib.sha256(fallback_prompt.encode("utf-8")).hexdigest()[:20]
    con = _db()
    try:
        chain = routes()
        for provider in chain:
            route_model = ("agent:" + agent if agent else tier) if provider == "claude" else model
            if provider == "anthropic":
                route_model = os.environ.get("ANTHROPIC_FALLBACK_MODEL", "").strip() or CLAUDE_MODELS[family][0]
            if provider in ("gemini", "groq"):
                from ai_fallback import extras
                route_model = extras.config()[provider]["model"]
            row = con.execute("SELECT until FROM cooldown WHERE provider=?", (provider,)).fetchone()
            if row and row[0] > time.time():
                _event(con, provider, route_model, "cooldown", request)
                continue
            try:
                if provider == "claude":
                    answer = primary()
                    if _CLI_LIMIT_REPLY.match(answer.strip()):
                        raise Unavailable("quota")
                elif provider == "anthropic":
                    system = guard + ("\n\n" + instructions if agent else "")
                    answer = _anthropic(system, prompt, family, images, timeout, con)
                elif provider == "codex":
                    answer = _codex(fallback_prompt, model, effort, images, cwd, timeout)
                else:
                    if provider == "api":
                        answer = _api(fallback_prompt, model, effort, images, timeout, con)
                    else:
                        from ai_fallback import extras
                        answer = extras.call(provider, fallback_prompt, model, images, timeout, con)
                if not answer.strip():
                    raise RuntimeError("Resposta em branco; resultado descartado")
                _event(con, provider, route_model, "ok", request)
                return answer
            except (RuntimeError, subprocess.TimeoutExpired, FileNotFoundError) as exc:
                if not (isinstance(exc, (Unavailable, subprocess.TimeoutExpired, FileNotFoundError))
                        or availability_error(str(exc))):
                    raise
                # Shared, finite cooldown: no repeated calls to an exhausted route
                # for every beat. Paid budgets are re-evaluated each request, and a
                # failure about this one request (refusal, cut-off, too large) does
                # not pause the route for the next ones.
                per_request = str(exc) in ("anthropic_refusal", "anthropic_incomplete", "anthropic_http_413")
                if provider != "api" and not per_request:
                    con.execute("INSERT OR REPLACE INTO cooldown VALUES(?,?)", (provider, time.time() + 300))
                    con.commit()
                _event(con, provider, route_model, "unavailable", request)
        raise Unavailable("Rotas de IA indisponíveis ou orçamento atingido. Progresso já salvo permanece; retome mais tarde.")
    finally:
        con.close()
