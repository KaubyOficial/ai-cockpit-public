# AI Cockpit

A local web app for chatting with several AI backends side by side (Claude, OpenAI, Gemini, Groq, OpenRouter, NVIDIA NIM, plus the Claude Code and Codex command-line agents). When a backend runs out of quota or fails, the conversation moves to the next one automatically and carries its context along. Runs only on the Python 3.14 standard library; the front end is plain JavaScript served from `web/`.

> **Language note:** the user interface, the log and error messages, and most code comments are in Brazilian Portuguese. This README and the bundled `packages/ai_fallback` package are in English.

## Requirements

- Windows 10/11 (the window launcher, the folder picker, the Recycle Bin handling and the hidden-start scripts use Win32 APIs; the HTTP server and the chat chain themselves are plain Python).
- Python 3.14 on `PATH` as `python`.
- At least one backend you can use:
  - API keys for any of Gemini, Groq, OpenRouter, NVIDIA NIM, Anthropic, OpenAI (one file per key, see [Keys](#keys)); and/or
  - the [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI logged in with a subscription; and/or
  - the Codex CLI logged in with ChatGPT.
- Optional: Microsoft Edge (own app window), [free-claude-code](https://github.com/Alishahryar1/free-claude-code) (free models for the `claude_code_fcc` and `fcc` backends), [ai-memory](https://github.com/akitaonrails/ai-memory) (shared memory between conversations). Node.js is only needed to run the front-end tests.

## Setup

```
git clone https://github.com/KaubyOficial/ai-cockpit-public.git
cd ai-cockpit-public
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1
```

`setup.ps1` checks Python 3.14, installs free-claude-code with `uv tool install` only if it is missing and `uv` exists, runs `scripts\instalar-ai-memory.ps1` (it downloads and runs the ai-memory release installer from GitHub; use `-NoInstall` to skip that), and ends with `python -m cockpit doctor --setup`. It never edits `PATH` or your CLI configuration. `-NoInstall` only checks. The shared `ai_fallback` layer ships inside the repository (`packages/ai_fallback`), so nothing else has to be copied.

`python -m cockpit doctor --setup` is read-only: it prints a checklist (Python, `claude`, `codex`, `packages\ai_fallback`, FCC, ai-memory, each key file present/absent) with the action for every missing item. Key values are never printed.

## Keys

One file per key in `~\.secrets\<id>.key` (`gemini`, `groq`, `openrouter`, `nvidia`, `anthropic-fallback`, `openai-fallback`; the exact path of each backend is its `key_file` in `config\backends.json`). A key file wins over the environment variable `<ID>_API_KEY` (`OPENAI_API_KEY` and `ANTHROPIC_API_KEY` for the `api` and `anthropic` backends). Keys never go to logs, the screen or API responses.

## Use

```
python -m cockpit serve [--port 5297]        # http://127.0.0.1:5297 ; a busy port is refused, Ctrl+C stops
python -m cockpit open [--port 5297]         # start (if needed) and open the app in its own Edge window
python -m cockpit up [--port 5297]           # same, in the default browser
python -m cockpit down                       # stop the server and the FCC/ai-memory started by the cockpit
python -m cockpit chat --backend gemini "hello"        # new chat, one message; prints the answer and `chat: <id>`
python -m cockpit chat --chat <id> "and now?"           # continue a chat
python -m cockpit chat --backend claude_code --dir C:\path\to\project [--mode read|edit] "message"
python -m cockpit doctor [--probe X|all]     # backend state / one minimal real call per backend with a key
python -m cockpit status [--json] [--paid]   # quota of every backend (used, renews, cooldown)
python -m cockpit models [--probe X]         # model levels (config\models.json)
```

`abrir.cmd` and `parar.cmd` run `open` and `down` without a console window. `scripts\criar-atalho.ps1` creates two desktop shortcuts for them.

Data (chats, logs, process registry) goes to `data\` next to the code; set `COCKPIT_DATA_DIR` to use another folder and `COCKPIT_CONFIG_DIR` for another config folder.

### Backends

- **HTTP backends** (`gemini`, `groq`, `openrouter`, `nvidia`, `anthropic`, `api`): go through `packages/ai_fallback`, which keeps one usage ledger and one cooldown table. Models marked `tools: true` in the config can read, create, edit, move, delete files and run commands in the chat folder (modes `read`, `ask` = asks before every write or command, `edit`). Deletion goes to the Recycle Bin.
- **Claude Code / Codex** (`claude_code`, `codex`): run the real CLI in the chat folder with your subscription login. They stay out of the automatic order and are chosen per chat. `--mode read` is read-only; `--mode edit` can write.
- **Free models via FCC**: `python -m cockpit fcc start|stop|status` runs the free-claude-code proxy on `127.0.0.1:8082`, which feeds the `claude_code_fcc` and `fcc` backends.
- **Memory**: `python -m cockpit memory start|stop|status` runs an ai-memory server on `127.0.0.1:49374` for shared memory across chats.

### Switching backends

Changing a chat's backend (or an automatic fallback) hands the conversation over. HTTP backends receive the full history; CLI backends receive a summary of what their own session has not seen yet (limit `handoff_max_chars` in `config\backends.json`).

### HTTP API

The server answers only to `Host: 127.0.0.1/localhost`, sends no CORS headers, and requires `Content-Type: application/json` on writes. Main routes: `GET /api/backends`, `GET|POST /api/chats`, `GET|PATCH|DELETE /api/chats/<id>`, `POST /api/chats/<id>/messages` (Server-Sent Events stream), `GET|PUT /api/config`, `GET /api/status`, `GET /api/commands`.

## Configuration

- `config\backends.json`: defaults (backend order, models, daily caps, `key_file` per backend).
- `config\models.json`: model levels per backend.
- `config\local.json`: your local overrides (ignored by git). Merged per backend over the defaults; its `order` replaces the default one.

## Tests

```
python -m pytest tests -q                       # offline, uses fake CLIs/servers (about 10 minutes)
node --test tests/js/*.test.js                  # front-end tests
python -m pytest packages/ai_fallback/tests -q  # the bundled fallback layer
COCKPIT_REAL=1 python -m pytest tests/test_claude_code_real.py tests/test_codex_real.py -q   # REAL calls to your subscriptions (few, minimal)
```

Tests marked `_real` are skipped unless `COCKPIT_REAL=1`.

## Limitations

- Windows only for the window, folder picker and process management features.
- The interface language is Portuguese (Brazil); there is no translation layer.
- The chat shares quota and cooldown with anything else that uses the same `ai_fallback` ledger on the machine.
- Codex does not ask before writing: in `ask` mode it refuses instead of running unattended.
- Free-tier limits and model names in `config\` reflect what was measured when written; adjust them to your accounts.
