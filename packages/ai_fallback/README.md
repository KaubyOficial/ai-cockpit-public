# ai_fallback

A small, stdlib-only Python package that sends a text (or vision) job to the first
available AI backend and moves to the next one when a backend is out of quota,
unreachable or refuses. Usage, cooldowns and daily token budgets are kept in a local
SQLite file (no prompts or keys are stored, only a request hash, provider, model and counts).

## Routes

`runtime.routes()` is the single place that defines the order:

1. Claude API (paid, per token)
2. Claude CLI (subscription, needs `claude` on PATH)
3. Codex CLI (subscription, needs ChatGPT login)
4. OpenAI API (paid, daily token budgets)
5. Gemini, then Groq (free tiers, configured in `providers.json`)

Quota, rate-limit, credit and network errors advance to the next route (the failed
route is paused for 5 minutes). A refusal or a truncated answer advances without
pausing the route. A plain HTTP 400 is a configuration error and is raised.

## Use

```python
from ai_fallback import runtime
text = runtime.complete("Summarise this.", model="sonnet")   # see runtime.complete for arguments
```

`chat.py` adds multi-message chat for one provider (`chat.chat_route(...)`) on the
same ledger and cooldown table.

## Key files and environment variables

Keys are read only when a route needs them. Defaults live under `~/.secrets/`.

| What | Default | Override |
|---|---|---|
| Claude API key | `~/.secrets/anthropic-fallback.key` | `ANTHROPIC_FALLBACK_KEY_FILE` |
| OpenAI API key | `~/.secrets/openai-fallback.key` | `AI_FALLBACK_KEY_FILE`, or `OPENAI_API_KEY` |
| Gemini / Groq | `key_file` in `providers.json` (`~` is expanded) | `GEMINI_API_KEY` / `GROQ_API_KEY`; the key file wins |

Other variables:

- `AI_FALLBACK_ENABLED=0`: disable the fallback entirely.
- `AI_FALLBACK_ANTHROPIC=0`: drop the Claude API route.
- `AI_FALLBACK_FREE_ONLY=1`: keep only the subscription routes (Claude CLI, Codex).
- `ANTHROPIC_FALLBACK_MODEL`: force one Claude model for every level.
- `AI_FALLBACK_CODEX_EXE`: path of the Codex executable (otherwise PATH, then the Windows Store app folder).
- `AI_FALLBACK_MAX_OUTPUT_TOKENS` (default 16384, range 256-32768), `AI_FALLBACK_ANTHROPIC_MAX_TOKENS` (default 32000).
- `AI_FALLBACK_STATE_DIR`: state directory (default `state/` next to the code).
- `AI_FALLBACK_PROVIDERS_FILE`: alternative provider configuration.

Model levels map `haiku`, `sonnet`, `opus`, `fable` to Claude models on the Claude routes and
to GPT models on the Codex/OpenAI routes (see `CLAUDE_MODELS` and the OpenAI table in `runtime.py`).

## Limits

- Claude API: no daily cap; usage is recorded in the ledger.
- OpenAI API: two shared daily token budgets (2,100,000 and 220,000 tokens, UTC day) for the model groups listed in `TOKEN_GROUPS`. A call reserves input plus maximum output before it is made.
- Gemini and Groq: local daily request and token caps in `providers.json` (Gemini 20 requests / 200,000 tokens, Groq 1,000 / 200,000; Groq is disabled until a key is configured). Adjust them to your account.
- Subprocess routes never receive API keys through the environment.

## Diagnostics and tests

```
python doctor.py --status          # configuration and usage, no key is read
python doctor.py --probe anthropic # one minimal real call (also: codex, api, gemini, groq)
python -m pytest tests -q          # fully simulated, no network
```
