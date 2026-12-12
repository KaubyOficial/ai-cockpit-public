"""Optional providers. Local ceilings are not a claim of free account credit."""
import base64
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
from .runtime import Unavailable, _day


def config():
    path = Path(os.environ.get("AI_FALLBACK_PROVIDERS_FILE", str(Path(__file__).with_name("providers.json"))))
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for item in cfg.values():  # "~" in key_file is expanded here, where the file is read
        if item.get("key_file"):
            item["key_file"] = os.path.expanduser(item["key_file"])
    return cfg


def configured():
    return tuple(name for name, value in config().items()
                 if name in ("gemini", "groq") and value.get("enabled") is True)


def _post(url, payload, headers, timeout):
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={**headers, "Content-Type": "application/json",
                                              "User-Agent": "ai-fallback/1.0 (+ai-cockpit)"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        # 402 = prepaid credit at zero: the provider is out, not misconfigured.
        if exc.code in (401, 402, 403, 404, 413, 429, 500, 502, 503, 504):
            raise Unavailable("extra_http_" + str(exc.code)) from None
        raise RuntimeError("Provedor adicional HTTP " + str(exc.code)) from None
    except (urllib.error.URLError, TimeoutError):
        raise Unavailable("extra_network") from None


def _reserve(con, provider, cfg, amount):
    con.execute("CREATE TABLE IF NOT EXISTS extra_usage(id INTEGER PRIMARY KEY, day TEXT, provider TEXT, reserved INTEGER, actual INTEGER)")
    con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        day = _day()
        count, tokens = con.execute("SELECT COUNT(*),COALESCE(SUM(COALESCE(actual,reserved)),0) FROM extra_usage WHERE day=? AND provider=?", (day, provider)).fetchone()
        if count >= cfg["daily_requests"] or tokens + amount > cfg["daily_tokens"]:
            raise Unavailable("extra_daily_budget")
        row = con.execute("INSERT INTO extra_usage(day,provider,reserved) VALUES(?,?,?)", (day, provider, amount))
        con.commit()
        return row.lastrowid
    except BaseException:
        con.rollback()
        raise


def call(provider, prompt, openai_model, images, timeout, con):
    cfg = config()[provider]
    if cfg.get("enabled") is not True or openai_model not in cfg["openai_levels"]:
        raise Unavailable("extra_level_not_configured")
    if images and provider == "groq":
        raise Unavailable("extra_text_only")
    # The key file wins over the environment: a shell opened before a key swap keeps
    # the old value.
    key = ""
    if cfg.get("key_file"):
        try:
            key = Path(cfg["key_file"]).read_text(encoding="utf-8-sig").strip()
        except OSError:
            key = ""
    if not key:
        key = os.environ.get(provider.upper() + "_API_KEY", "").strip()
    if not key:
        raise Unavailable("extra_key_missing")
    if not key or re.search(r"\s", key):
        raise Unavailable("extra_key_invalid")
    model = cfg["model"]
    if not re.fullmatch(r"[a-zA-Z0-9/._-]+", model):
        raise ValueError("ID de modelo inválido")
    for field in ("daily_requests", "daily_tokens", "max_output_tokens"):
        if type(cfg[field]) is not int or cfg[field] <= 0:
            raise ValueError("Cota adicional inválida: " + field)
    maximum = cfg["max_output_tokens"]
    if provider == "gemini":
        parts = [{"text": prompt}]
        for image in images:
            import mimetypes
            path = Path(image)
            mime = mimetypes.guess_type(path.name)[0]
            if mime not in ("image/png", "image/jpeg", "image/webp"):
                raise ValueError("Formato de imagem não suportado")
            parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}})
        content = {"contents": [{"role": "user", "parts": parts}]}
        url = "https://generativelanguage.googleapis.com/v1beta/models/" + model
        headers = {"x-goog-api-key": key}
        counted = _post(url + ":countTokens", content, headers, timeout).get("totalTokens")
        if type(counted) is not int or counted < 0:
            raise Unavailable("extra_count_unknown")
        rid = _reserve(con, provider, cfg, counted + maximum)
        result = _post(url + ":generateContent", {**content, "generationConfig": {"maxOutputTokens": maximum}}, headers, timeout)
        usage = result.get("usageMetadata", {}).get("totalTokenCount")
        candidates = result.get("candidates", [])
        finish = candidates[0].get("finishReason") if candidates else None
        answer = "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []) if not p.get("thought")) if candidates else ""
    else:
        amount = len(prompt.encode("utf-8")) + 256 + maximum
        if amount > cfg.get("max_request_tokens", 8000):
            raise Unavailable("extra_request_too_large")
        rid = _reserve(con, provider, cfg, amount)
        result = _post("https://api.groq.com/openai/v1/chat/completions",
                       {"model": model, "messages": [{"role": "user", "content": prompt}],
                        "max_completion_tokens": maximum}, {"Authorization": "Bearer " + key}, timeout)
        usage = result.get("usage", {}).get("total_tokens")
        choices = result.get("choices", [])
        finish = choices[0].get("finish_reason") if choices else None
        answer = choices[0].get("message", {}).get("content", "") if choices else ""
    if type(usage) is int and usage >= 0:
        con.execute("UPDATE extra_usage SET actual=? WHERE id=?", (usage, rid))
        con.commit()
    if finish not in ("STOP", "stop") or not isinstance(answer, str) or not answer.strip():
        raise Unavailable("extra_incomplete_output")
    return answer
