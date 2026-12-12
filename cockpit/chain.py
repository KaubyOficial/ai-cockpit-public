"""Cadeia do app e troca automática de backend (Story 1.5).

`chain_for` monta a cadeia de um pedido: o backend do chat primeiro, depois os da
`order` da config, sem repetir; pula desligado, pago com `paid=False`, sem chave e em
pausa (cooldown). `run` percorre a cadeia e emite eventos (dicts) que o servidor SSE
(Story 1.6) repassa tal e qual:

    {"type": "delta", "text"}                     trecho da resposta do backend atual
    {"type": "tool", "name", "file", "detail"}    o agente usou uma ferramenta (backend de CLI, ou HTTP
                                                  com o laço de `agent_tools`; mesmo formato nos dois)
    {"type": "notice", "kind": "no_tools", "text"}  aviso antes de responder: "este modelo não edita arquivos"
    {"type": "status", "phase", "detail", "since", "from"?}  o que o pedido está fazendo AGORA (Story 9.4):
                                                  "aguardando" (HTTP, detail = backend) | "pensando" (CLI) |
                                                  "ferramenta" (detail = "editando app.js", "executando: …") |
                                                  "escrevendo" (1º texto) | "parado" (o dono apertou Parar);
                                                  `since` = epoch (s) do início da fase, nunca anda para trás;
                                                  `from` = backend que caiu, quando a fase veio de uma troca
    {"type": "reset"}                             descartar o parcial já mostrado
    {"type": "fallback", "from", "to", "reason", "model", "tier"?}  troca de backend (também gravada no chat);
                                                  `model` = o que entra (Épico 10: o nível do chat vai junto, ou o
                                                  mais próximo abaixo; `tier` = o nível que ele usou)
    {"type": "handoff", "from", "to", "chars", "via"}  contexto passado ao backend que entra
                                                  (também gravado no chat; ver `handoff.py`)
    {"type": "memory", "state", "project"?, "chars"?, "reason"?, "label"?}  memória compartilhada
                                                  (ai-memory, ver `memory.py`): "on" = contexto do
                                                  projeto injetado no sistema dos backends HTTP;
                                                  "off" = "memória desligada", o chat segue normal
    {"type": "done", "text", "model", "usage", "backend", "switched", "elapsed_ms", "tier"}  resposta gravada
                                                  (`tier` = nível usado, ou None quando valeu o padrão do ⚙)
                                                  (o tempo total também vai em `messages[].elapsed_ms`)
    {"type": "error", "message", "retry_at"?, "elapsed_ms"}  fim sem resposta (também gravado no chat)

Ferramentas (Story 9.6): em "pode editar" (`ask`/`edit`) a cadeia prefere os backends com `tools`
(CLI tem agente próprio; HTTP com `tools: true`); o que não edita só entra depois e avisa. Backend
HTTP com `tools` e pasta de projeto recebe um `agent_tools.Session` (em "só ler", só as ferramentas de
leitura). O que um backend já fez com ferramentas segue para o próximo na frente da mensagem
(evento `handoff` com `via: "tools"`), e vai gravado na resposta (`tools` da mensagem).

Regra de troca = a de `ai_fallback.runtime.complete()`: troca se a falha é `Unavailable`,
`TimeoutError` ou `availability_error(texto)`; erro de configuração (400 comum, ValueError)
para com `error` na tela, sem trocar e sem pausar. Antes de trocar, falha que não é só
deste pedido grava cooldown de 5 min na MESMA tabela da produção (o que ela grava vale
aqui e vice-versa). Nada de texto de conversa nem de chave vai ao log.
"""
import inspect
import os
import time

from . import backends as backends_mod
from . import agent_tools, approval, chats, config as config_mod, files, handoff, keys, memory, models as models_mod, skills
from .logsetup import get_logger

layer = backends_mod.layer
runtime = backends_mod.runtime

COOLDOWN_SECONDS = 300
REASON_PAID_OFF = "pago desligado"
REASON_UNKNOWN = "backend desconhecido"
REASON_MAX = 200
REASON_NO_TOOLS = "sem ferramenta de arquivos"
REASON_NO_ASK = "não pede permissão"
READ_ONLY_EVENTS = frozenset({"read", "ls", "grep", "glob", "toolsearch", "websearch", "webfetch"})

log = get_logger("chain")


def _hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


def _clean(text):
    text = keys.mask_secrets(" ".join(str(text).split()))
    return text[:REASON_MAX] or "falha sem detalhe"


def chain_for(chat, config, backends):
    """([(id, Backend)], [(id, motivo)]): quem tenta, em ordem, e quem foi pulado.

    Ordem: o backend do chat, depois a `order` da config, sem repetir. Pula, nesta
    ordem de checagem: backend desconhecido, desligado, pago com `chat["paid"]` falso,
    que não serve a este chat (`usable_for`: CLI sem pasta de projeto), sem chave, em pausa.
    """
    wanted = []
    for backend_id in [chat.get("backend"), *config.get("order", [])]:
        if isinstance(backend_id, str) and backend_id not in wanted:
            wanted.append(backend_id)
    paid_ok = bool(chat.get("paid"))
    chain, skipped = [], []
    for backend_id in wanted:
        backend = backends.get(backend_id)
        if backend is None:
            skipped.append((backend_id, REASON_UNKNOWN))
        elif not backend.enabled:
            skipped.append((backend_id, backends_mod.REASON_DISABLED))
        elif backend.paid and not paid_ok:
            skipped.append((backend_id, REASON_PAID_OFF))
        elif not backend.usable_for(chat)[0]:
            skipped.append((backend_id, backend.usable_for(chat)[1]))
        else:
            ok, reason = backend.available()
            if ok:
                chain.append((backend_id, backend))
            else:
                skipped.append((backend_id, reason))
    return chain, skipped


def apply_tier(backend, chat):
    """(backend, escolha): o backend com o modelo do NÍVEL do chat (Épico 10, 5.1/5.2) e o que a
    `models.resolve_tier` decidiu; sem nível, backend sem tabela (FCC) ou nada utilizável, o backend
    segue com o padrão do ⚙ e a escolha é None. É a mesma regra no backend do chat e em cada fallback:
    o nível vai junto, e quem não o tem usa o mais próximo abaixo."""
    picked = models_mod.resolve_tier(backend.id, (chat or {}).get("tier"), (chat or {}).get("effort"))
    if picked is None or not hasattr(backend, "with_model"):
        return backend, None
    return backend.with_model(picked["model"], picked["effort"]), picked


def _pause(backend):
    """Cooldown de 5 min na tabela compartilhada (linha `backend.cooldown_id`); estado
    ilegível não derruba o app."""
    backend_id = backend.cooldown_id
    try:
        layer.set_cooldown(backend_id, COOLDOWN_SECONDS)
    except Exception as exc:  # noqa: BLE001 - o log diz o que houve, o chat segue
        log.warning("não consegui pausar %s: %s", backend_id, _clean(exc))
        return False
    return True


def _switchable(exc):
    return (isinstance(exc, (runtime.Unavailable, TimeoutError))
            or runtime.availability_error(str(exc)))


def _usage_tokens(usage):
    def num(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    usage = usage if isinstance(usage, dict) else {}
    return {"input": num(usage.get("input_tokens")), "output": num(usage.get("output_tokens"))}


def _sessions(chat_id, new):
    """`cli_session` do chat com as sessões novas somadas às antigas (a sessão do
    outro CLI fica guardada). {} se não há nada novo ou o backend mandou lixo."""
    if not isinstance(new, dict) or not new:
        return {}
    merged = dict(chats.load(chat_id).get("cli_session") or {})
    merged.update(new)
    try:
        chats._check_cli_session(merged)
    except ValueError as exc:
        log.warning("chat %s: sessão de CLI ignorada (%s)", chat_id, _clean(exc))
        return {}
    return merged


def _exhausted(tried, skipped, backends=None):
    """(mensagem, retry_at|None) quando nenhum backend respondeu. Nunca inventa horário."""
    ids = [bid for bid, _ in tried] + [bid for bid, reason in skipped
                                         if reason.startswith("em pausa")]
    backends = backends or {}
    untils = []
    for backend_id in ids:
        try:
            until = layer.cooldown_until(getattr(backends.get(backend_id), "cooldown_id", backend_id))
        except Exception:  # noqa: BLE001
            until = None
        if until:
            untils.append(until)
    if untils:
        retry_at = min(untils)
        return f"todas as rotas indisponíveis; volta em {_hhmm(retry_at)}", retry_at
    parts = [f"{bid} ({reason})" for bid, reason in [*tried, *skipped]]
    return "todas as rotas indisponíveis: " + (", ".join(parts) or "nenhum backend configurado"), None


def run(chat_id, text, *, config=None, backends=None, system=None, approver=None):
    """Gerador de eventos de um pedido (ver o módulo). Grava a mensagem do usuário,
    percorre a cadeia, grava a resposta (ou o evento de erro) no chat.

    `approver(action, target, detail, diff) -> "allow" | "allow_always" | "deny"` é o gancho único
    de aprovação das ferramentas dos backends HTTP (`agent_tools`); sem ele, tudo é liberado."""
    cancel = agent_tools.begin(chat_id)
    try:
        yield from _run(chat_id, text, config, backends, system, approver, cancel)
    except chats.ChatNotFound:
        log.warning("chat %s sumiu durante o pedido", chat_id)
        yield {"type": "error", "message": f"o chat '{chat_id}' não existe mais"}
    finally:
        agent_tools.end(chat_id, cancel)


def _record_error(chat_id, from_, message):
    try:
        chats.add_event(chat_id, "error", from_=from_, to=None, reason=message)
    except chats.ChatNotFound:
        raise
    except Exception as exc:  # noqa: BLE001 - a tela já recebe o erro; só avisa no log
        log.warning("evento de erro não gravado em %s: %s", chat_id, _clean(exc))


SUBAGENT_SAVE_SECONDS = 2.0   # cartão "rodando": no máximo 1 gravação a cada 2 s (a 1ª e a terminal sempre)
_save_clock = time.monotonic  # os testes trocam o relógio


_SUBAGENT_STATE_TEXT = {"done": "terminou", "failed": "falhou", "stopped": "foi parado"}


def _save_subagent(chat_id, card):
    """Grava o cartão do subagente (já terminado) nos eventos do chat; falha de gravação só vai ao log."""
    try:
        chats.upsert_subagent(chat_id, card)
    except chats.ChatNotFound:
        raise
    except Exception as exc:  # noqa: BLE001 - a tela já recebeu o cartão
        log.warning("subagente não gravado em %s: %s", chat_id, _clean(exc))


class _Status:
    """Fabrica os eventos `status`: `since` é o relógio de parede e só cresce; a fase atual fica guardada
    para não repetir "escrevendo" a cada trecho."""

    def __init__(self):
        self.phase = None
        self._last = 0.0

    def make(self, phase, detail=None, **extra):
        self._last = max(time.time(), self._last)
        self.phase = phase
        event = {"type": "status", "phase": phase, "detail": detail, "since": self._last}
        event.update({k: v for k, v in extra.items() if v is not None})
        return event


_EDIT_NAMES = frozenset({"edit", "write", "multiedit", "notebookedit", "file_change"})


def event_label(item, project_dir=None):
    """Texto humano de um passo de agente de CLI: "editando app.js", "executando: npm test"."""
    name = str(item.get("name") or "ferramenta")
    key = name.lower()
    file = item.get("file") if isinstance(item.get("file"), str) else ""
    detail = str(item.get("detail") or "")
    shown = ""
    if file:
        shown = os.path.basename(file.rstrip("/\\"))
        if project_dir:
            try:
                shown = os.path.relpath(file, project_dir).replace("\\", "/") if not os.path.relpath(
                    file, project_dir).startswith("..") else shown
            except ValueError:
                pass
    if key in ("command", "bash"):
        return "executando: " + detail[:80] if detail else "executando um comando"
    if key.endswith("__delegar"):  # ponte MCP do `delegar` (Claude Code FCC)
        return "delegando tarefas"
    if key in _EDIT_NAMES:
        return "editando " + shown if shown else "editando um arquivo"
    if key == "read":
        return "lendo " + shown if shown else "lendo um arquivo"
    if key in ("ls", "glob"):
        return "listando " + (shown or detail[:60] or "a pasta")
    if key == "grep":
        return "buscando " + (detail[:60] or shown or "no projeto")
    return "usando " + name + (" " + shown if shown else "")


def _has_tools(backend, mode=None):
    """Edita arquivos neste app? CLI: agente próprio. HTTP: `tools: true` na config E um `send` que
    aceita o laço (`agent`); um backend que troca o `send` sem esse parâmetro só conversa. Em "pode
    editar pedindo" (`ask`) o backend ainda precisa saber PEDIR (`can_ask`: o Codex não sabe)."""
    if not getattr(backend, "tools", False):
        return False
    if mode == "ask" and not getattr(backend, "can_ask", True):
        return False
    if getattr(backend, "kind", "http") == "cli":
        return True
    try:
        return "agent" in inspect.signature(backend.send).parameters
    except (TypeError, ValueError):
        return False


def _prefer_tools(chain, mode=None):
    """Em "pode editar": quem tem ferramenta primeiro (ordem estável); quem só conversa depois."""
    with_tools = [(bid, b) for bid, b in chain if _has_tools(b, mode)]
    without = [(bid, b) for bid, b in chain if not _has_tools(b, mode)]
    return with_tools + without if with_tools and without else chain


def _session_for(chat, backend, mode, chat_id, config, approver, cancel, clock=None, delegator=None):
    """(Session | None, texto do aviso | None) deste backend neste chat. `delegator` liga a ferramenta `delegar`
    (só o agente principal; o subagente nunca recebe: profundidade 1)."""
    if not _has_tools(backend):
        return None, f"{agent_tools.NOTICE_NO_TOOLS} ({backend.id}): ele só conversa; copie o código da resposta"
    folder = chat.get("project_dir")
    if not isinstance(folder, str) or not folder.strip():
        return None, f"{backend.id} não pode mexer em arquivos: escolha a pasta do projeto do chat"
    try:
        return agent_tools.Session(folder, chat_id=chat_id, mode=mode, approve=approver, config=config,
                                   cancel=cancel, clock=clock, delegator=delegator), None
    except files.FileError as exc:
        return None, f"{backend.id} não pode mexer em arquivos: {exc.message}"


DELEGATE_BRIDGE_PROMPT = ("Você tem a ferramenta MCP delegar: cada item de 'tarefas' ({titulo, instrucao, nivel?, backend?}) "
                          "vira um subagente do cockpit que roda em paralelo na mesma pasta; o texto final de cada um volta a você.")


def _new_delegator(chat, chat_id, mode, config, backends, approver, cancel, clock):
    """O `Delegator` da mensagem. Import tardio: `subagents` importa a cadeia."""
    from . import subagents

    def approver_for(subagent, cancel_all, backend_id):
        if approver is not None:
            return approver
        return approval.registry.approver_for(chat_id, cancel_all, backend_id, subagent) if mode == "ask" else None
    return subagents.Delegator(chat=chat, chat_id=chat_id, mode=mode, config=config, backends=backends, cancel=cancel,
                               clock=clock, approver_for=approver_for)


def _event_summary(item):
    """Linha de resumo de um passo de ferramenta: a do laço HTTP, ou montada do evento de um agente de CLI."""
    if item.get("summary"):
        return item["summary"]
    name = str(item.get("name") or "")
    if not name or name.lower() in READ_ONLY_EVENTS:
        return None
    parts = [f"usou {name}", item.get("file"), item.get("detail")]
    return " ".join(str(p) for p in parts if p)[:200]


def _run(chat_id, text, config, backends, system, approver=None, cancel=None):
    if not isinstance(text, str) or not text.strip():
        yield {"type": "error", "message": "mensagem vazia"}
        return
    config = config if config is not None else config_mod.load_config()
    backends = backends if backends is not None else backends_mod.load_backends(config)

    started = time.monotonic()
    # teto de tempo da MENSAGEM (Épico 10, decisão 5.8): um relógio para todos os backends da cadeia
    clock = agent_tools.MessageClock(agent_tools.settings(config)["max_message_seconds"], started)
    st = _Status()
    came_from = None
    before = chats.load(chat_id)  # histórico SEM a mensagem nova: o backend a acrescenta
    chain, skipped = chain_for(before, config, backends)
    chosen = before.get("backend")
    mode = before.get("mode") or "read"
    if mode in ("ask", "edit"):
        chain = _prefer_tools(chain, mode)
    chats.append_message(chat_id, "user", text, backend=chosen, model=before.get("model"))
    for backend_id, reason in skipped:
        log.info("chat %s: %s pulado (%s)", chat_id, backend_id, reason)

    # `pending` = (de onde, motivo) da troca que será anunciada quando o próximo começar.
    pending = None
    for backend_id, reason in skipped:
        if backend_id == chosen:
            pending = (chosen, reason)
    if (pending is None and chain and chain[0][0] != chosen
            and chosen in [bid for bid, _ in chain]):
        # o escolhido só conversa (ou, em "pedindo", não sabe pedir) e há quem edite: anuncia a troca
        pending = (chosen, REASON_NO_ASK if mode == "ask" and getattr(backends.get(chosen), "tools", False)
                   else REASON_NO_TOOLS)
    tried = []
    delegator = None  # `delegar` (Épico 10, 10.4): um só por mensagem, para os limites 4/8 valerem na mensagem inteira
    done_steps, step_source = [], None  # o que backends anteriores JÁ fizeram com ferramentas neste pedido

    # Memória compartilhada: todo backend recebe o contexto do projeto no sistema (HTTP: prompt de
    # sistema; Claude Code: --append-system-prompt; Codex: developer_instructions). Os hooks do
    # ai-memory nos CLIs só injetam o handoff da sessão anterior (medido 10/11), que some na
    # sessão seguinte; as páginas já resumidas só chegam por esta busca. A busca é feita uma vez,
    # quando o 1º backend vai começar. Falha = "memória desligada".
    mem_text, mem_event, mem_done = "", None, False

    for backend_id, backend in chain:
        if tried and clock.expired():
            # o tempo da mensagem acabou entre um backend e o próximo: não tenta outro, resume o que foi feito
            final = clock.stop_text(done_steps)
            log.warning("chat %s: teto de tempo da mensagem estourou antes de %s", chat_id, backend_id)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            chats.append_message(chat_id, "assistant", final, backend=tried[-1][0], model=None,
                                 tools=done_steps, elapsed_ms=elapsed_ms)
            yield {"type": "delta", "text": final}
            yield {"type": "done", "text": final, "model": None, "usage": None, "backend": tried[-1][0],
                   "switched": tried[-1][0] != chosen, "elapsed_ms": elapsed_ms}
            return
        backend, picked = apply_tier(backend, before)  # o nível do chat vai junto em cada backend da cadeia
        if pending is not None:
            event = {"type": "fallback", "from": pending[0], "to": backend_id,
                     "reason": pending[1], "model": getattr(backend, "model", None), "tier": picked["tier"] if picked else None}
            chats.add_event(chat_id, "fallback", from_=event["from"], to=backend_id,
                            reason=event["reason"], model=event["model"])
            log.info("chat %s: troca %s -> %s (%s)", chat_id, event["from"], backend_id,
                     event["reason"])
            yield event
            came_from = pending[0]
            pending = None

        # Status (Story 9.4): HTTP não tem stream (a resposta chega inteira), CLI "pensa" e fala aos poucos.
        yield st.make("aguardando" if backend.kind == "http" else "pensando", backend_id, **{"from": came_from})

        # Troca manual (o chat foi mudado de backend) ou automática (fallback): o backend que
        # entra recebe o contexto. Mesma regra para as duas; só muda quem escolheu o backend.
        plan = handoff.plan_for(before, backend, handoff.max_chars(config), backends)
        outgoing = text
        if not getattr(backend, "native_slash", False):
            # Codex/HTTP: `/nome` vira o texto da skill como instrução (o Claude Code a expande sozinho)
            outgoing, skill_name = skills.expand(text, before.get("project_dir"))
            if skill_name:
                yield {"type": "notice", "kind": "skill",
                       "text": skills.NOTE_INJECTED.format(name=skill_name, backend=backend_id)}
        if done_steps:
            note = agent_tools.handoff_note(done_steps, step_source)
            outgoing = note + "\n\n" + outgoing
            chats.add_event(chat_id, "handoff", from_=step_source, to=backend_id,
                            reason=f"{len(note)} caracteres via tools")
            yield {"type": "handoff", "from": step_source, "to": backend_id, "chars": len(note), "via": "tools"}
        if plan is not None:
            event = plan.event()
            chats.add_event(chat_id, "handoff", from_=plan.source, to=backend_id,
                            reason=plan.reason())
            log.info("chat %s: contexto %s -> %s (%d caracteres, via %s)", chat_id,
                     plan.source, backend_id, plan.chars, plan.via)
            outgoing = plan.compose(outgoing)
            yield event

        if not mem_done:
            mem_done = True
            mem_text, mem_info = memory.prepare(before, text, config)
            if mem_info is not None and mem_info.pop("announce", False):
                mem_event = {"type": "memory", **mem_info}
                if mem_info["state"] == memory.STATE_OFF:
                    mem_event["label"] = memory.LABEL_OFF
                yield mem_event

        shown = False
        done = None
        session = None
        saved_at = {}  # id do cartão -> quando gravei o último retrato "rodando"
        cards = {}  # subagentes deste backend: id -> último retrato (o que ainda "roda" vira "parado" se ele falhar)
        try:
            sent_system = memory.compose(system, mem_text)
            if backend.kind == "http" and mode in ("read", "ask", "edit"):
                # "pode editar pedindo": o pedido vai à tela (cartão `approval`); sem `approver` injetado
                # (testes), o registro de `approval.py` cuida; em `edit` ninguém pergunta
                asker = approver if approver is not None else (
                    approval.registry.approver_for(chat_id, cancel, backend_id) if mode == "ask" else None)
                if delegator is None and _has_tools(backend):
                    delegator = _new_delegator(before, chat_id, mode, config, backends, approver, cancel, clock)
                session, why = _session_for(before, backend, mode, chat_id, config, asker, cancel, clock,
                                            delegator if _has_tools(backend) else None)
                if session is not None:
                    sent_system = agent_tools.compose_system(sent_system, session.system_prompt())
                elif mode in ("ask", "edit"):
                    # nunca finge que editou: avisa antes de responder e proíbe o "criei o arquivo"
                    yield {"type": "notice", "kind": "no_tools", "text": why}
                    sent_system = agent_tools.compose_system(sent_system, agent_tools.NO_TOOLS_PROMPT)
            send_chat = before
            if getattr(backend, "supports_delegate", False) and approval.registry.server_url:
                # Claude Code FCC: o `delegar` chega pela ponte MCP do cockpit (token deste pedido, vale só nele)
                if delegator is None:
                    delegator = _new_delegator(before, chat_id, mode, config, backends, approver, cancel, clock)
                send_chat = {**before, "_delegate": {"url": approval.registry.server_url,
                                                     "token": approval.registry.issue_token(chat_id, delegator=delegator)}}
                sent_system = agent_tools.compose_system(sent_system, DELEGATE_BRIDGE_PROMPT)
            stream = (backend.send(before, outgoing, sent_system, agent=session) if session is not None
                      else backend.send(send_chat, outgoing, sent_system))
            for item in stream:
                kind = item.get("type")
                if kind == "delta":
                    shown = True
                    if st.phase != "escrevendo":
                        yield st.make("escrevendo", backend_id)
                    yield {"type": "delta", "text": item.get("text", "")}
                elif kind == "status":  # o laço de ferramentas HTTP anuncia o passo ANTES de executá-lo
                    yield st.make(item.get("phase") or "ferramenta", item.get("detail"))
                elif kind == "subagent":  # cartão de subagente (Épico 10): a tela troca o cartão pelo `id`
                    previous = cards.get(item.get("id"))
                    cards[item.get("id")] = item
                    if item.get("state") == "running":
                        if item.get("step") and (previous is None or previous.get("step") != item.get("step")):
                            yield st.make("ferramenta", f"subagente {item.get('title')}: {item['step']}")
                    elif previous is None or previous.get("state") == "running":
                        line = f"subagente «{item.get('title')}» {_SUBAGENT_STATE_TEXT.get(item.get('state'), item.get('state'))}"
                        if item.get("text"):
                            line += ": " + " ".join(str(item["text"]).split())[:120]
                        done_steps.append(line)
                        step_source = backend_id
                    if item.get("state") != "running":
                        _save_subagent(chat_id, item)
                    elif _save_clock() - saved_at.get(item.get("id"), -SUBAGENT_SAVE_SECONDS) >= SUBAGENT_SAVE_SECONDS:
                        saved_at[item.get("id")] = _save_clock()  # reabrir com a resposta rodando mostra o cartão
                        _save_subagent(chat_id, item)
                    yield item
                elif kind == "tool":
                    if "summary" not in item:  # agente de CLI: o evento chega quando o passo começa
                        yield st.make("ferramenta", event_label(item, before.get("project_dir")))
                    line = _event_summary(item)
                    if line:
                        done_steps.append(line)
                        step_source = backend_id
                    yield {"type": "tool", "name": item.get("name"), "file": item.get("file"),
                           "detail": item.get("detail")}
                elif kind == "done":
                    done = item
            if done is None:
                raise RuntimeError("o backend terminou sem resposta")
            if not str(done.get("text", "")).strip():
                raise RuntimeError("resposta em branco; resultado descartado")
        except Exception as exc:  # noqa: BLE001 - classificada logo abaixo
            for card in cards.values():  # o backend caiu ou foi parado: subagente que "rodava" não roda mais
                if card.get("state") == "running":
                    stopped = {**card, "state": "stopped",
                               "reason": "parado" if cancel is not None and cancel.is_set()
                               else "o backend parou antes do fim deste subagente"}
                    _save_subagent(chat_id, stopped)
                    yield stopped
            if shown:
                yield {"type": "reset"}
            if cancel is not None and cancel.is_set():
                # "Parar": o agente morto não é falha do backend; nada de cooldown nem de próximo backend
                _record_error(chat_id, backend_id, "parado")
                yield st.make("parado", backend_id)
                yield {"type": "error", "message": f"{backend_id}: parado",
                       "elapsed_ms": int((time.monotonic() - started) * 1000)}
                return
            reason = _clean(exc)
            if not _switchable(exc):
                message = f"{backend_id}: {reason}"
                log.warning("chat %s: %s falhou sem trocar (%s)", chat_id, backend_id,
                            type(exc).__name__)
                _record_error(chat_id, backend_id, message)
                yield {"type": "error", "message": message,
                       "elapsed_ms": int((time.monotonic() - started) * 1000)}
                return
            paused = False
            if not backends_mod.is_per_request(exc, backend_id):
                paused = _pause(backend)
            log.info("chat %s: %s indisponível (%s)%s", chat_id, backend_id, reason,
                     "; pausado 5 min" if paused else "")
            tried.append((backend_id, reason))
            pending = (backend_id, reason)
            continue

        model = done.get("model") or backend.model
        elapsed_ms = int((time.monotonic() - started) * 1000)
        chats.append_message(chat_id, "assistant", done["text"], backend=backend_id,
                             model=model, tokens=_usage_tokens(done.get("usage")), tools=done_steps,
                             elapsed_ms=elapsed_ms)
        switched = backend_id != chosen
        fields = {}
        if switched:
            fields["backend"] = backend_id
            if model:
                fields["model"] = model
        elif picked is not None and model and model != before.get("model"):
            fields["model"] = model  # o nível trocou o modelo: o chat guarda o que RESPONDEU
        sessions = _sessions(chat_id, done.get("cli_session"))
        if sessions:
            fields["cli_session"] = sessions
        if fields:
            chats.set_fields(chat_id, **fields)
        log.info("chat %s: respondido por %s", chat_id, backend_id)
        memory.record_async(chat_id, config,
                            {bid for bid, b in backends.items() if b.kind == "cli"})
        yield {"type": "done", "text": done["text"], "model": model,
               "usage": done.get("usage"), "backend": backend_id, "switched": switched,
               "elapsed_ms": elapsed_ms, "tier": picked["tier"] if picked else None}
        return

    message, retry_at = _exhausted(tried, skipped, backends)
    log.warning("chat %s: %s", chat_id, message)
    _record_error(chat_id, chosen, message)
    event = {"type": "error", "message": message, "elapsed_ms": int((time.monotonic() - started) * 1000)}
    if retry_at:
        event["retry_at"] = retry_at
    yield event
