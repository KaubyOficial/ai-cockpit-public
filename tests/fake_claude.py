"""CLI falso que imita o `claude -p --output-format stream-json` (Story 2.1).

Lê o prompt do stdin e escreve no stdout o mesmo desenho de eventos que o Claude
Code real (medido no spike 0.1 e na Story 2.1): `system/init`, `stream_event`
(`message_start`, `content_block_delta` com `text_delta`), `assistant`,
`rate_limit_event` e `result`. O que ele faz depende de uma marca no prompt:

    #limit      resposta de limite da assinatura, `is_error` true, exit 1
    #limit0     a mesma frase de limite, mas sem erro e exit 0
    #ratelimit  rate_limit_event "rejected" + result de erro sem frase conhecida
    #crash      stderr "boom", sem stdout, exit 1
    #crashlimit stderr "429 too many requests", sem stdout, exit 1
    #tool       sem streaming parcial: assistant com tool_use (Write, Bash) e texto
    #multi      2 mensagens do assistant (uma antes e outra depois de uma ferramenta)
    #measured   além do evento simples, o `rate_limit_event` medido no spike 0.1 (seven_day 0.04)
    #mcp        `init` com mcp_servers não vazio
    #notjson    uma linha que não é JSON no meio do stream
    #slow       dorme 30 s antes de responder
    #hang       diz "começo", sobe um neto que dorme e fica pendurado (PIDs em FAKE_CLAUDE_PIDS)
    #replay:X   reemite, linha a linha, o stream REAL gravado em tests/fixtures/claude_subagents_X.jsonl
                (spike 10.3: edit_parallel, edit_background, read_agent, ask_bridge...), sem o campo `_t`;
                FAKE_CLAUDE_REPLAY_DELAY=0.5 espera meio segundo entre as linhas
    #subcrash   chama o `Agent`, o subagente começa e o processo morre sem `result` (cartão tem de virar "parado")
    (--resume de sessão que ele não conhece: result de erro, como o real)

Cada chamada acrescenta uma linha JSON em FAKE_CLAUDE_LOG (argv, cwd, stdin e se a
chave ANTHROPIC_API_KEY chegou). A "memória" da sessão fica em FAKE_CLAUDE_STATE.
"""
import json
import re
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


MEASURED_EVENT = (
    '{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","resetsAt":1794697200,'
    '"rateLimitType":"seven_day","overageStatus":"rejected","overageDisabledReason":"out_of_credits",'
    '"isUsingOverage":false,"unifiedWindows":{"seven_day":{"utilization":0.04,"resetsAt":1794697200,'
    '"status":"allowed"}}},"uuid":"00000000-0000-4000-8000-000000000001",'
    '"session_id":"00000000-0000-4000-8000-000000000002"}')


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    argv = sys.argv[1:]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "argv": argv, "cwd": os.getcwd(), "stdin": prompt,
                "has_api_key": "ANTHROPIC_API_KEY" in os.environ,
                "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
                "auth_token": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
                "extra": os.environ.get("FAKE_EXTRA"),
            }) + "\n")
    state = Path(os.environ.get("FAKE_CLAUDE_STATE", "."))
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    session = resume or str(uuid.uuid4())
    memory = state / f"{session}.txt"
    if resume and not memory.exists():
        # sessão desconhecida deste CLI falso: comporta-se como o real faria
        emit({"type": "result", "subtype": "error", "is_error": True, "session_id": session,
              "result": f"No conversation found with session ID: {session}"})
        sys.exit(1)
    turns = int(memory.read_text()) + 1 if memory.exists() else 1
    memory.write_text(str(turns))

    servers = [{"name": "x", "status": "connected"}] if "#mcp" in prompt else []
    emit({"type": "system", "subtype": "init", "session_id": session, "model": "claude-fake-1",
          "mcp_servers": servers, "permissionMode": "default", "apiKeySource": "none"})
    emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}, "session_id": session})
    if "#measured" in prompt:  # evento literal medido no spike 0.1 (Story 3.2)
        # the recorded reset date is in the past: move every reset 3 days ahead of now
        emit(json.loads(re.sub(r'("resetsAt":\s*)\d+', rf"\g<1>{int(time.time()) + 3 * 86400}", MEASURED_EVENT)))

    def message(msg_id, content):
        emit({"type": "assistant", "session_id": session,
              "message": {"id": msg_id, "model": "claude-fake-1", "role": "assistant",
                          "content": content}})

    def streamed(msg_id, text):
        emit({"type": "stream_event", "session_id": session,
              "event": {"type": "message_start", "message": {"id": msg_id}}})
        half = max(1, len(text) // 2)
        for piece in (text[:half], text[half:]):
            if piece:
                emit({"type": "stream_event", "session_id": session,
                      "event": {"type": "content_block_delta", "index": 0,
                                "delta": {"type": "text_delta", "text": piece}}})
        message(msg_id, [{"type": "text", "text": text}])

    if "#crash" in prompt and "#crashlimit" not in prompt:
        sys.stderr.write("boom\n")
        sys.exit(1)
    if "#crashlimit" in prompt:
        sys.stderr.write("429 too many requests\n")
        sys.exit(1)
    if "#slow" in prompt:
        time.sleep(30)
    if "#hang" in prompt:
        streamed("m1", "começo")
        grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        Path(os.environ["FAKE_CLAUDE_PIDS"]).write_text(
            json.dumps({"child": os.getpid(), "grandchild": grandchild.pid}))
        time.sleep(600)
    if "#replay:" in prompt:
        name = prompt.split("#replay:", 1)[1].split()[0]
        fixture = Path(__file__).resolve().parent / "fixtures" / f"claude_subagents_{name}.jsonl"
        for line in fixture.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                record.pop("_t", None)
                emit(record)
                time.sleep(float(os.environ.get("FAKE_CLAUDE_REPLAY_DELAY") or 0))  # câmera lenta (olhar a tela)
        return
    if "#subcrash" in prompt:
        message("m1", [{"type": "tool_use", "id": "toolu_sub1", "name": "Agent",
                        "input": {"description": "Ler tudo", "prompt": "leia", "subagent_type": "general-purpose"}}])
        emit({"type": "system", "subtype": "task_started", "task_id": "task1", "tool_use_id": "toolu_sub1",
              "description": "Ler tudo", "subagent_type": "general-purpose", "is_backgrounded": False})
        sys.stderr.write("boom\n")
        sys.exit(1)
    if "#notjson" in prompt:
        sys.stdout.write("isto não é json\n")
        sys.stdout.flush()

    usage = {"input_tokens": 2, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 30,
             "output_tokens": 5}
    final = {"type": "result", "subtype": "success", "is_error": False, "session_id": session,
             "num_turns": 1, "total_cost_usd": 0.001, "usage": usage}

    if "#limit0" in prompt or "#limit" in prompt:
        phrase = "You've hit your limit · resets 5pm"
        streamed("m1", phrase)
        emit({**final, "result": phrase, "is_error": "#limit0" not in prompt})
        sys.exit(0 if "#limit0" in prompt else 1)
    if "#ratelimit" in prompt:
        emit({"type": "rate_limit_event", "session_id": session,
              "rate_limit_info": {"status": "rejected", "rateLimitType": "seven_day"}})
        emit({**final, "result": "Request rejected", "is_error": True})
        sys.exit(1)
    if "#tool" in prompt:
        message("m1", [{"type": "tool_use", "id": "t1", "name": "Write",
                        "input": {"file_path": "criado.txt", "content": "x"}},
                       {"type": "tool_use", "id": "t2", "name": "Bash",
                        "input": {"command": "echo   oi\n  > outro.txt"}}])
        message("m2", [{"type": "text", "text": "Feito sem streaming."}])
        emit({**final, "result": "Feito sem streaming."})
        return
    if "#multi" in prompt:
        streamed("m1", "Vou criar o arquivo.")
        message("m1", [{"type": "tool_use", "id": "t1", "name": "Edit",
                        "input": {"file_path": "a.txt", "old_string": "A", "new_string": "B"}}])
        streamed("m2", "Pronto.")
        emit({**final, "result": "Pronto."})
        return

    text = f"turno {turns}: {prompt.strip()}"
    streamed("m1", text)
    emit({**final, "result": text})


if __name__ == "__main__":
    main()
