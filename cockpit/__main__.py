"""Ponto de entrada: `python -m cockpit <subcomando>`.

    serve [--port 5297] [--services]         servidor local (HTTP + SSE); --services sobe antes o FCC e
                                             o ai-memory que a config liga e os prende ao servidor
    up [--port 5297] [--no-browser] [--hidden]   abre o cockpit sem terminal: já no ar = só abre o navegador;
                                             senão sobe `serve --services` escondido e espera a porta
    open [--port 5297] [--hidden]            como `up`, mas na janela própria (Edge --app, perfil data/janela);
                                             janela já aberta = só a traz para a frente; sem Edge = navegador.
                                             No modo janela, FECHAR a janela para o cockpit (um vigia escondido
                                             chama o mesmo caminho do `down` depois de uns segundos)
    down [--port 5297] [--hidden]            para o servidor e o FCC/ai-memory que o cockpit subiu (nunca um de fora)
    chat --backend X [--pago] [--chat ID] [--dir PASTA] [--mode read|edit] [MENSAGEM]
                                             conversa pela linha de comando; --dir/--mode valem
                                             para os backends de CLI (agente na pasta do projeto)
    doctor [--probe X]                       estado dos backends / 1 chamada real mínima
    doctor --setup                           lista ✔/✘ do que falta neste PC, com a ação (só lê;
                                             roda mesmo sem packages\ai_fallback; o setup.ps1 a chama)
    status [--json] [--paid] [--refresh]     saldo de cada backend (usado, renova, cooldown)
    fcc start|stop|status                    sobe / derruba / mostra o proxy free-claude-code
                                             (modelos grátis para o claude_code_fcc e o fcc)
    memory start|stop|status                 sobe / derruba / mostra o servidor ai-memory
                                             (memória compartilhada entre as conversas)
    models [--probe X] [--switch] [--json]   níveis de modelo (config/models.json); --probe mede cada
                                             modelo (1 chamada + 1 com ferramenta) e grava
                                             data/models-probe.json; --switch mede a troca de modelo
                                             no meio da conversa (Claude Code e Codex)
"""
import argparse
import json
import sys
from pathlib import Path

from . import dialogs, janela, setupcheck
from .config import ConfigError, load_config
from .logsetup import setup_console, setup_logging

# Os módulos abaixo importam `ai_fallback` ao carregar. Sem `packages\ai_fallback` (pasta
# apagada ou incompleta) o import falha, e `doctor --setup` precisa rodar assim mesmo para dizer o ✘:
# por isso a falha (pacote ausente ou velho demais) é guardada e só os outros subcomandos a reportam.
try:
    from . import backends as backends_mod
    from . import chain, chats, doctor, fcc, janela_watch, launcher, memory_server, procs, quota, quota_codex, server
    _HEAVY_IMPORT_ERROR = None
except Exception as exc:  # noqa: BLE001 - ai_fallback ausente (AiFallbackNotFound) ou velho (AttributeError/ImportError)
    _HEAVY_IMPORT_ERROR = exc

EXIT_USAGE = 2
EXIT_INTERRUPTED = 130
EXIT_ERROR = 1
EXIT_SHOWN = 3   # falhou e já mostrou a janela (--hidden): o .vbs não mostra outra


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m cockpit", description="AI Cockpit")
    sub = parser.add_subparsers(dest="command", required=True)
    doc = sub.add_parser("doctor", help="estado dos backends; --probe faz 1 chamada real mínima")
    doc.add_argument("--probe", metavar="ID", help="id do backend, ou all")
    doc.add_argument("--setup", action="store_true",
                     help="lista ✔/✘ do que falta neste PC, com a ação (só lê)")
    st = sub.add_parser("status", help="saldo de cada backend: usado, quando renova, cooldown")
    st.add_argument("--json", action="store_true", help="imprime a lista em JSON")
    st.add_argument("--paid", action="store_true", help="avalia as rotas pagas como ligadas")
    st.add_argument("--refresh", action="store_true", help="ignora o cache de 60 s do Codex")
    fcc_cmd = sub.add_parser("fcc", help="proxy local free-claude-code: start | stop | status")
    fcc_cmd.add_argument("action", choices=("start", "stop", "status"))
    mem_cmd = sub.add_parser("memory", help="servidor ai-memory (memória): start | stop | status")
    mem_cmd.add_argument("action", choices=("start", "stop", "status"))
    mdl = sub.add_parser("models", help="níveis de modelo por backend; --probe mede de verdade")
    mdl.add_argument("--probe", metavar="ID", help="id do backend (com níveis em config/models.json), ou all")
    mdl.add_argument("--switch", action="store_true",
                     help="mede a troca de modelo no meio da conversa (Claude Code e Codex)")
    mdl.add_argument("--json", action="store_true", help="imprime o resultado em JSON")
    srv = sub.add_parser("serve", help="sobe o servidor local (HTTP + SSE)")
    srv.add_argument("--port", type=int, default=server.DEFAULT_PORT,
                     help=f"porta (padrão {server.DEFAULT_PORT}); ocupada = recusa, não pula")
    srv.add_argument("--services", action="store_true",
                     help="sobe antes o FCC e o ai-memory ligados na config e os prende ao servidor")
    up_cmd = sub.add_parser("up", help="abre o cockpit sem terminal (idempotente)")
    up_cmd.add_argument("--port", type=int, default=server.DEFAULT_PORT)
    up_cmd.add_argument("--no-browser", action="store_true", help="não abre o navegador")
    up_cmd.add_argument("--hidden", action="store_true",
                        help="sem console: erro e aviso viram janela do Windows")
    open_cmd = sub.add_parser("open", help="abre o cockpit na janela própria (Edge --app); idempotente")
    open_cmd.add_argument("--port", type=int, default=server.DEFAULT_PORT)
    open_cmd.add_argument("--hidden", action="store_true",
                          help="sem console: erro e aviso viram janela do Windows")
    watch_cmd = sub.add_parser("watch-window", help=argparse.SUPPRESS)   # interno: o `open` o sobe escondido
    watch_cmd.add_argument("--port", type=int, default=server.DEFAULT_PORT)
    watch_cmd.add_argument("--server-pid", type=int, required=True)
    down_cmd = sub.add_parser("down", help="para o servidor e o que o cockpit subiu")
    down_cmd.add_argument("--port", type=int, default=server.DEFAULT_PORT)
    down_cmd.add_argument("--hidden", action="store_true", help="mostra o resultado numa janela")
    cht = sub.add_parser("chat", help="conversa pela linha de comando (sem servidor)")
    cht.add_argument("--backend", metavar="X", help="backend do chat (obrigatório sem --chat)")
    cht.add_argument("--pago", action="store_true", help="libera as rotas pagas neste chat")
    cht.add_argument("--chat", metavar="ID", help="continua um chat existente")
    cht.add_argument("--dir", metavar="PASTA",
                     help="pasta do projeto (backends de CLI); vira o cwd do agente")
    cht.add_argument("--mode", choices=chats.MODES,
                     help="read = só ler (padrão); edit = pode editar (CLI)")
    cht.add_argument("message", nargs="?", metavar="MENSAGEM",
                     help="manda 1 mensagem e sai; sem ela, modo interativo (/sair termina)")
    return parser


def run_serve(args):
    setup_logging()
    try:
        launcher.run_server(args.port, load_config(), with_services=args.services)
    except server.PortBusy as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    return 0


def _open_chat(args, config, backends):
    """Chat a usar: o existente (atualizado por --backend/--pago) ou um novo. Devolve o id."""
    if args.backend is not None and args.backend not in backends:
        raise ValueError(f"backend desconhecido: {args.backend}; disponíveis: "
                         + ", ".join(sorted(backends)))
    project_dir = None
    if args.dir is not None:
        folder = Path(args.dir).expanduser().resolve()
        if not folder.is_dir():
            raise ValueError(f"--dir não é uma pasta: {args.dir}")
        project_dir = str(folder)
    if args.chat:
        chats.load(args.chat)
        fields = {}
        if project_dir is not None:
            fields["project_dir"] = project_dir
        if args.mode is not None:
            fields["mode"] = args.mode
        if args.backend is not None:
            fields["backend"] = args.backend
            fields["model"] = backends[args.backend].model
        if args.pago:
            fields["paid"] = True
        if fields:
            chats.set_fields(args.chat, **fields)
        return args.chat
    if args.backend is None:
        raise ValueError("falta --backend (ou use --chat ID para continuar um chat)")
    backend = backends[args.backend]
    return chats.new_chat(backend.id, backend.model, paid=args.pago, project_dir=project_dir,
                          mode=args.mode or "read")["id"]


def _send_one(chat_id, text, config, backends):
    """Uma mensagem pela cadeia, imprimindo à medida que chega. True se terminou em error."""
    printed = False
    failed = False
    for event in chain.run(chat_id, text, config=config, backends=backends):
        kind = event["type"]
        if kind == "delta":
            print(event["text"], end="", flush=True)
            printed = printed or bool(event["text"])
        elif kind == "reset":
            if printed:
                print()
            print("[resposta parcial descartada]", flush=True)
            printed = False
        elif kind == "fallback":
            if printed:
                print()
                printed = False
            print(f"[trocou de {event['from']} para {event['to']}: {event['reason']}]",
                  flush=True)
        elif kind == "handoff":
            if printed:
                print()
                printed = False
            print(f"[contexto passado de {event['from']} para {event['to']}: "
                  f"{event['chars']} caracteres via {event['via']}]", flush=True)
        elif kind == "done":
            if not printed:
                print(event["text"], end="")
            print(flush=True)
        elif kind == "error":
            if printed:
                print(flush=True)
            print(f"erro: {event['message']}", file=sys.stderr, flush=True)
            failed = True
    return failed


def run_chat(args):
    setup_logging()
    config = load_config()
    backends = backends_mod.load_backends(config)
    try:
        chat_id = _open_chat(args, config, backends)
    except chats.ChatNotFound as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (ValueError, chats.ChatCorrupt) as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return EXIT_USAGE
    failed = False
    try:
        if args.message is not None:
            failed = _send_one(chat_id, args.message, config, backends)
        else:
            failed = _interactive(chat_id, config, backends)
    except KeyboardInterrupt:
        print(f"{chr(10)}chat: {chat_id}")
        return EXIT_INTERRUPTED
    finally:
        procs.kill_all()  # nenhum agente sobrevive ao chat (NFR8)
    print(f"chat: {chat_id}")
    return EXIT_ERROR if failed else 0


def _interactive(chat_id, config, backends):
    """Linha a linha até `/sair` ou EOF. Devolve se o ÚLTIMO pedido terminou em error."""
    stdin = sys.stdin
    reconfigure = getattr(stdin, "reconfigure", None)
    if reconfigure is not None and not stdin.isatty():
        reconfigure(encoding="utf-8")
    tty = stdin.isatty()
    failed = False
    while True:
        if tty:
            print("> ", end="", file=sys.stderr, flush=True)
        line = stdin.readline()
        if not line:
            break
        text = line.strip()
        if text == "/sair":
            break
        if not text:
            continue
        failed = _send_one(chat_id, text, config, backends)
    return failed


def run_doctor(args):
    if args.setup:
        return setupcheck.main(["--setup"])
    config = load_config()
    if not args.probe:
        print(json.dumps(doctor.status(config), ensure_ascii=False, indent=2))
        return 0
    ids = list(config["order"]) if args.probe == "all" else [args.probe]
    failed = False
    for bid in ids:
        ok, message = doctor.probe(bid, config)
        print(f"{bid}: {message}")
        failed = failed or (not ok and not message.startswith("SKIP"))
    return 1 if failed else 0


def run_models(args):
    from . import models as models_mod
    setup_logging()
    config = load_config()
    try:
        table = models_mod.load_models()
        if args.probe and args.probe != "all" and args.probe not in table:
            raise ValueError(f"backend sem níveis em config/models.json: {args.probe}; com níveis: "
                             + ", ".join(table))
    except ValueError as exc:   # ModelsError também é ValueError
        print(f"erro: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.probe or args.switch:
        if args.probe:
            targets = list(table) if args.probe == "all" else [args.probe]
            paid = [b for b in targets if config["backends"].get(b, {}).get("paid")]
            if paid:
                print("aviso: chamadas PAGAS (poucos tokens, centavos): " + ", ".join(paid),
                      file=sys.stderr, flush=True)

            if "gemini" in targets:
                print("aviso: Gemini grátis tem teto diário por modelo (ex.: 20 pedidos/dia no gemini-3.6-flash) e "
                      "esta medição gasta 2 por modelo; a falha 429 pode ser o teto do dia, não o modelo.",
                      file=sys.stderr, flush=True)

            def show(bid, tier, rec):
                print(f"{bid}/{tier}: {'OK' if rec['ok'] else 'FAIL'} {rec['model']}"
                      + (f" ({rec['why']})" if rec.get("why") else ""), file=sys.stderr, flush=True)
            data = models_mod.run_probe(args.probe, config, table, on_result=show)
        else:
            data = models_mod.load_probe()
        if args.switch:
            data["switch"] = models_mod.run_switch(config, table)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            if args.probe:
                print(models_mod.format_table(data))
                cost = models_mod.total_cost(data)
                if cost is not None:
                    print(f"custo de lista informado pelas CLIs (assinatura, não é cobrança): US$ {cost:.4f}")
                print(f"gravado em {models_mod.probe_path()}")
            for bid, result in (data.get("switch") or {}).items() if args.switch else ():
                print(f"troca {bid}: {result.get('first')} -> {result.get('second')}: "
                      f"lembrou={result.get('remembered')} {result.get('why') or ''}".rstrip())
        return 0
    data = models_mod.load_probe()
    measured = data.get("backends") or {}
    if args.json:
        print(json.dumps({"models": table, "probe": data}, ensure_ascii=False, indent=2))
        return 0
    for bid, tiers in table.items():
        for tier in models_mod.ordered_tiers(tiers):
            entry = tiers[tier]
            rec = (measured.get(bid) or {}).get(tier)
            state = "nao medido" if rec is None else ("ok" if rec["ok"] else f"FALHOU: {rec.get('why')}")
            effort = f" [{entry['effort']}]" if entry.get("effort") else ""
            print(f"{bid:<11} {tier:<11} {entry['model']}{effort}  ({entry['label']})  {state}")
    if data.get("date"):
        print(f"última medição: {data['date']}")
    return 0


def run_status(args):
    config = load_config()
    backends = backends_mod.load_backends(config)
    if args.refresh:
        quota_codex.reset_cache()
    entries = quota.status_all(config, backends, paid=args.paid)
    if args.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
    else:
        print(quota.format_table(entries))
    return 0


def run_fcc(args):
    setup_logging()
    return fcc.main(args.action, load_config())


def run_up(args):
    setup_logging()
    return launcher.up(load_config(), args.port, open_browser=not args.no_browser,
                       hidden=args.hidden)


def run_open(args):
    setup_logging()
    janela_watch.mark_opening()   # antes de tudo: um vigia em carência não pára o servidor debaixo deste `open`

    def opener(url):
        shown = janela.open_app(url, hidden=args.hidden)
        if shown in ("aberta", "focada"):   # só o modo janela tem vigia; navegador padrão nunca para sozinho
            janela_watch.ensure(args.port)

    try:
        return launcher.up(load_config(), args.port, hidden=args.hidden, opener=opener)
    finally:
        janela_watch.clear_opening()


def run_watch_window(args):
    setup_logging()
    return janela_watch.run(args.port, args.server_pid, load_config())


def run_down(args):
    setup_logging()
    return launcher.down(load_config(), args.port, hidden=args.hidden)


def run_memory(args):
    setup_logging()
    return memory_server.main(args.action, load_config())


def main(argv=None):
    setup_console()
    arguments = sys.argv[1:] if argv is None else list(argv)
    if arguments[:1] == ["doctor"] and "--setup" in arguments:
        return setupcheck.main(arguments[1:])  # antes de tudo: não depende do ai_fallback
    if _HEAVY_IMPORT_ERROR is not None:
        message = f"erro: {_HEAVY_IMPORT_ERROR}{chr(10)}confira o que falta com: python -m cockpit doctor --setup"
        print(message, file=sys.stderr)
        if arguments[:1] in (["up"], ["open"], ["down"]) and "--hidden" in arguments:
            dialogs.message_box("AI Cockpit", message)   # sem console o erro de cima some
            return EXIT_SHOWN
        return EXIT_ERROR
    args = build_parser().parse_args(argv)
    try:
        if args.command == "doctor":
            return run_doctor(args)
        if args.command == "status":
            return run_status(args)
        if args.command == "models":
            return run_models(args)
        if args.command == "serve":
            return run_serve(args)
        if args.command == "chat":
            return run_chat(args)
        if args.command == "fcc":
            return run_fcc(args)
        if args.command == "memory":
            return run_memory(args)
        if args.command == "up":
            return run_up(args)
        if args.command == "open":
            return run_open(args)
        if args.command == "down":
            return run_down(args)
        if args.command == "watch-window":
            return run_watch_window(args)
    except ConfigError as exc:
        print(f"erro de configuração: {exc}", file=sys.stderr)
        if args.command in ("up", "open", "down") and args.hidden:
            dialogs.message_box("AI Cockpit", f"Erro de configuração:{chr(10)}{exc}")
            return EXIT_SHOWN
        return 2
    except Exception as exc:  # noqa: BLE001 - escondido, uma exceção calada seria falha calada
        if args.command in ("up", "open", "down") and args.hidden:
            dialogs.message_box("AI Cockpit", f"Erro inesperado ({type(exc).__name__}):{chr(10)}{exc}")
            return EXIT_SHOWN
        raise
    return 2


if __name__ == "__main__":
    sys.exit(main())
