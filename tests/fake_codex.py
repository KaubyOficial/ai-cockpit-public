"""CLI falso que imita o `codex exec --json` (Story 2.2).

Lê o prompt do stdin (argumento `-`) e escreve no stdout o desenho de eventos que o Codex
real mostrou nas medições (spike 0.2 e Story 2.2): `thread.started`, `turn.started`,
`item.started`/`item.completed` (`agent_message`, `command_execution`) e `turn.completed`.
O que ele faz depende de uma marca no prompt:

    #limit      evento `error` + `turn.failed` com a frase de limite de uso, exit 1
    #limit0     a frase de limite como resposta normal, exit 0
    #crash      stderr "boom", sem stdout, exit 1
    #crashlimit stderr "429 too many requests", sem stdout, exit 1
    #warn       um `error` de aviso (reconectando) no meio, mas o turno termina bem
    #tool       um comando do shell (embrulhado em PowerShell) e uma mudança de arquivo
    #multi      2 mensagens do agente
    #empty      turno completo sem nenhuma mensagem
    #notjson    uma linha que não é JSON no meio do stream
    #slow       dorme 30 s antes de responder
    #hang       diz "começo", sobe um neto que dorme e fica pendurado (PIDs em FAKE_CODEX_PIDS)
    (`resume` de thread que ele não conhece: erro no stderr, exit 1, como o real)

Cada chamada acrescenta uma linha JSON em FAKE_CODEX_LOG (argv, cwd, stdin e quais chaves de
API chegaram). A "memória" do thread fica em FAKE_CODEX_STATE.
"""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    argv = sys.argv[1:]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "argv": argv, "cwd": os.getcwd(), "stdin": prompt,
                "keys": [k for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")
                         if k in os.environ],
                "extra": os.environ.get("FAKE_EXTRA"),
            }) + "\n")
    state = Path(os.environ.get("FAKE_CODEX_STATE", "."))
    resume = argv[0] == "exec" and len(argv) > 1 and argv[1] == "resume"
    # no `resume` o id é o penúltimo argumento (antes do `-` do stdin)
    thread = argv[-2] if resume else str(uuid.uuid4())
    memory = state / f"{thread}.txt"
    if resume and not memory.exists():
        sys.stderr.write(f"Error: no saved session found with ID {thread}\n")
        sys.exit(1)
    turns = int(memory.read_text()) + 1 if memory.exists() else 1
    memory.write_text(str(turns))

    if "#crash" in prompt and "#crashlimit" not in prompt:
        sys.stderr.write("boom\n")
        sys.exit(1)
    if "#crashlimit" in prompt:
        sys.stderr.write("429 too many requests\n")
        sys.exit(1)

    emit({"type": "thread.started", "thread_id": thread})
    emit({"type": "turn.started"})
    if "#slow" in prompt:
        time.sleep(30)
    if "#notjson" in prompt:
        sys.stdout.write("isto não é json\n")
        sys.stdout.flush()
    if "#warn" in prompt:
        emit({"type": "error", "message": "Reconnecting... 1/5"})

    def say(text, item_id="item_0"):
        emit({"type": "item.completed", "item": {"id": item_id, "type": "agent_message", "text": text}})

    if "#hang" in prompt:
        say("começo")
        grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        Path(os.environ["FAKE_CODEX_PIDS"]).write_text(
            json.dumps({"child": os.getpid(), "grandchild": grandchild.pid}))
        time.sleep(600)

    usage = {"input_tokens": 25000, "cached_input_tokens": 13000, "cache_write_input_tokens": 0,
             "output_tokens": 5, "reasoning_output_tokens": 0}
    if "#limit0" in prompt:
        say("You've hit your usage limit. Try again later.")
    elif "#limit" in prompt:
        message = "You've hit your usage limit. Upgrade to Pro or try again at 5:00 PM."
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        sys.exit(1)
    elif "#empty" in prompt:
        pass
    elif "#tool" in prompt:
        command = ('"C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe" '
                   "-Command 'Get-Content   -LiteralPath\n leia.txt'")
        emit({"type": "item.started", "item": {"id": "item_1", "type": "command_execution",
                                               "command": command, "aggregated_output": "",
                                               "exit_code": None, "status": "in_progress"}})
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                                 "command": command, "aggregated_output": "X",
                                                 "exit_code": 0, "status": "completed"}})
        emit({"type": "item.completed", "item": {"id": "item_2", "type": "file_change",
                                                 "changes": [{"path": "novo.txt", "kind": "add"}],
                                                 "status": "completed"}})
        say("Feito.", "item_3")
    elif "#multi" in prompt:
        say("Vou olhar o arquivo.", "item_0")
        say("Pronto.", "item_1")
    else:
        say(f"turno {turns}: {prompt.strip()}")
    emit({"type": "turn.completed", "usage": usage})


if __name__ == "__main__":
    main()
