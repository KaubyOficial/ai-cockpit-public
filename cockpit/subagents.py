"""Subagentes do cockpit: a ferramenta `delegar` (Épico 10, Story 10.4, decisão 5.6).

Um modelo principal chama `delegar({"tarefas": [{titulo, instrucao, nivel?, backend?}, ...]})` e cada item vira um
SUBAGENTE: uma thread própria, com o `run_loop` do `agent_tools` (backend HTTP com ferramentas) ou uma chamada de CLI
(Claude Code, Claude Code FCC, Codex), na MESMA pasta e no MESMO modo do chat. O que volta ao modelo é o texto final de
cada um; os passos inteiros ficam no cartão (evento `subagent`, o mesmo contrato dos subagentes nativos do Claude Code).

Regras:
- paralelo de verdade (threads), no máximo `agent.subagents_parallel` (4) ao mesmo tempo e `agent.subagents_per_message`
  (8) por mensagem; o 5º em diante espera numa fila ("na fila" no cartão); o 9º é RECUSADO no resultado, com o motivo;
- profundidade 1: a sessão do subagente nunca recebe `delegar` (nem a CLI dele recebe a ponte, nem o `Agent` nativo);
- `backend` omitido = a cadeia do chat (mesma ordem, pago desligado, pausa/cooldown e troca automática); informado = ele
  primeiro, depois a cadeia normal; `nivel` omitido = o do chat. Codex em "pode editar pedindo" falha na hora com a
  recusa do Épico 09 (nunca edita calado); backend HTTP sem ferramenta só responde em texto (e o cartão diz);
- "Parar" (o evento de cancelamento do chat) derruba todos: laços HTTP pelo cancelamento compartilhado, CLIs pela árvore
  do PID de cada uma (tag própria por subagente; nunca por nome); os cartões terminam "parado" e nenhuma thread sobra;
- pedido de permissão do subagente cai no MESMO cartão de aprovação do chat, com "subagente «título» quer …";
- o relógio da mensagem (`MessageClock`) é um só: a espera dos subagentes conta, a espera do dono não;
- os eventos dos subagentes saem pelas threads para UMA fila e o gerador de `run` os entrega em ordem, sem perder nenhum
  no fim; para o Claude Code FCC o mesmo `Delegator` atende a ponte MCP (`delegate_bridge.py`, `run_sync`).
"""
import json
import queue
import secrets
import threading
import time

from . import agent_tools, approval, backends as backends_mod, chain as chain_mod, chats, models as models_mod, procs
from .logsetup import get_logger

log = get_logger("subagents")

TITLE_CHARS = 80
INSTRUCTION_CHARS = 20000
STEPS_MAX = 40
STEP_CHARS = 200
TEXT_CHARS = 20000
JOIN_SECONDS = 15.0
POLL_SECONDS = 0.1
SAVE_SECONDS = 2.0
MIN_SHARE_CHARS = 800

SUB_PROMPT = ("Você é um SUBAGENTE do cockpit: faça somente a tarefa abaixo, na pasta do projeto, e termine com a resposta "
              "final curta (o que achou ou fez, com os números e caminhos que importam). Você não pode delegar a outros.")
NO_TOOLS_STEP = "sem ferramentas neste backend: só responde em texto"
STATE_TEXT = {"done": "terminou", "failed": "falhou", "stopped": "parado", "refused": "recusada"}
EDIT_LABELS = ("editando", "executando")


def _short(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


class _Card:
    """Retrato do cartão de UM subagente. `event()` devolve o evento inteiro (a tela troca o cartão pelo `id`) ou None
    se nada mudou desde o último."""

    def __init__(self, card_id, title, backend, model):
        self.id, self.title, self.backend, self.model = card_id, title, backend, model
        self.state = "running"
        self.step = "na fila"
        self.since = time.time()
        self.steps = []          # [label, ok]
        self.text = ""
        self.reason = ""
        self.elapsed_ms = None
        self._last = None

    def start(self):
        self.since = time.time()
        self.step = "começando"

    def begin_step(self, label):
        self.end_step(True, only_open=True)  # CLI: o evento chega quando o passo COMEÇA; o anterior já acabou
        self.steps.append([_short(label, STEP_CHARS), None])
        del self.steps[:-STEPS_MAX]
        self.step = self.steps[-1][0]

    def end_step(self, ok, only_open=False):
        for step in reversed(self.steps):
            if step[1] is None:
                step[1] = ok
                return
            if only_open:
                return

    def note(self, label):
        """Passo que já nasce concluído (ex.: "caiu para o groq")."""
        self.steps.append([_short(label, STEP_CHARS), True])
        del self.steps[:-STEPS_MAX]

    def finish(self, state, text="", reason=""):
        self.end_step(state == "done", only_open=True)
        if state != "done":
            for step in self.steps:
                if step[1] is None:
                    step[1] = False
        self.state, self.text, self.reason = state, (text or "").strip()[:TEXT_CHARS], _short(reason, 300) if reason else ""
        self.step = ""
        self.elapsed_ms = int((time.time() - self.since) * 1000)

    def event(self):
        ev = {"type": "subagent", "id": self.id, "parent": None, "title": self.title, "backend": self.backend,
              "model": self.model, "state": self.state, "step": self.step, "since": self.since,
              "steps": [{"label": label, "ok": ok} for label, ok in self.steps]}
        if self.text:
            ev["text"] = self.text
        if self.reason:
            ev["reason"] = self.reason
        if self.elapsed_ms is not None:
            ev["elapsed_ms"] = self.elapsed_ms
        snapshot = json.dumps(ev, sort_keys=True)
        if snapshot == self._last:
            return None
        self._last = snapshot
        return ev


_DONE = object()   # fim de uma thread (vai depois do último evento dela, na mesma fila)


class Delegator:
    """Atende o `delegar` de UMA mensagem do chat (vários pedidos de `delegar` dividem os limites 4/8).

    `approver_for(subagent, cancel, backend_id)` devolve o gancho de aprovação do subagente (ou None = libera, como
    em "pode editar sem pedir"); `cancel` é o evento de "Parar" do chat; `clock` o `MessageClock` da mensagem."""

    def __init__(self, *, chat, chat_id, mode, config, backends, cancel, clock, approver_for=None):
        self.chat = dict(chat or {})
        self.chat_id = chat_id
        self.mode = mode
        self.config = config
        self.backends = backends
        self.parent_cancel = cancel if cancel is not None else threading.Event()
        self.cancel_all = threading.Event()   # "Parar" OU o gerador foi fechado: todos os subagentes param
        self.clock = clock
        self.approver_for = approver_for or (lambda subagent, cancel, backend_id: None)
        cfg = agent_tools.settings(config)
        self.cfg = cfg
        self.parallel = cfg["subagents_parallel"]
        self.per_message = cfg["subagents_per_message"]
        self._slots = threading.Semaphore(self.parallel)
        self._lock = threading.Lock()
        self._spawned = 0
        self._tags = set()                     # tags de `procs` das CLIs vivas (o "Parar" derruba cada árvore)

    # ---------------------------------------------------------------- argumentos

    def parse(self, args):
        """Lista de entradas (uma por item de `tarefas`, na ordem). Item inválido vira entrada recusada, com o motivo;
        `tarefas` ausente ou vazio = ValueError."""
        tasks = args.get("tarefas") if isinstance(args, dict) else None
        if not isinstance(tasks, list) or not tasks:
            raise ValueError("falta 'tarefas': uma lista de {titulo, instrucao, nivel?, backend?}")
        entries = []
        for number, task in enumerate(tasks, 1):
            entry = {"index": number, "title": f"tarefa {number}", "instruction": "", "nivel": None, "backend": None,
                     "refused": None}
            entries.append(entry)
            if not isinstance(task, dict):
                entry["refused"] = "o item deve ser um objeto {titulo, instrucao}"
                continue
            title, instruction = task.get("titulo"), task.get("instrucao")
            if isinstance(title, str) and title.strip():
                entry["title"] = _short(title, TITLE_CHARS)
            if not isinstance(instruction, str) or not instruction.strip():
                entry["refused"] = "falta 'instrucao' (texto com a tarefa completa)"
                continue
            if len(instruction) > INSTRUCTION_CHARS:
                entry["refused"] = f"'instrucao' com mais de {INSTRUCTION_CHARS} caracteres"
                continue
            entry["instruction"] = instruction.strip()
            level = task.get("nivel")
            if level not in (None, ""):
                if level not in models_mod.TIERS:
                    entry["refused"] = f"nivel '{_short(level, 40)}' desconhecido (use {', '.join(models_mod.TIERS)})"
                    continue
                entry["nivel"] = level
            backend = task.get("backend")
            if backend not in (None, ""):
                if not isinstance(backend, str) or backend not in self.backends:
                    entry["refused"] = (f"backend '{_short(backend, 40)}' desconhecido "
                                        f"(use um de: {', '.join(sorted(self.backends))})")
                    continue
                entry["backend"] = backend
        return entries

    # ---------------------------------------------------------------- execução

    def run(self, entries):
        """Gerador: roda as entradas em paralelo, entrega os eventos `subagent` à medida que mudam e DEVOLVE a lista de
        resultados (mesma ordem de `entries`; cada um `{index, id, title, backend, model, state, text, reason,
        changed}`, `state` = done | failed | stopped | refused). Levanta `Cancelled` DEPOIS de todos pararem quando o
        dono apertou "Parar"."""
        results = [None] * len(entries)
        workers = []
        events = queue.Queue()
        for position, entry in enumerate(entries):
            if entry["refused"] is None:
                with self._lock:
                    if self._spawned >= self.per_message:
                        entry["refused"] = (f"limite de {self.per_message} subagentes por mensagem; esta tarefa não "
                                            "rodou (peça ao dono ou refaça com menos tarefas)")
                    else:
                        self._spawned += 1
            if entry["refused"] is not None:
                results[position] = self._result(entry, None, "refused", reason=entry["refused"])
                continue
            card = _Card("dlg-" + secrets.token_hex(5), entry["title"], entry["backend"] or self.chat.get("backend"), None)
            worker = threading.Thread(target=self._worker, args=(entry, card, results, position, events), daemon=True,
                                      name=f"subagent-{card.id}")
            workers.append(worker)
            first = card.event()
            if first is not None:
                yield first  # o cartão aparece "na fila" antes de qualquer thread andar
        finished = threading.Event()
        watcher = threading.Thread(target=self._watch, args=(finished,), daemon=True, name="subagent-watch")
        watcher.start()
        try:
            for worker in workers:
                worker.start()
            pending = len(workers)
            while pending:
                try:
                    item = events.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    continue
                if item is _DONE:
                    pending -= 1
                else:
                    yield item
            while True:  # o que sobrou na fila (nada se perde no fim)
                try:
                    item = events.get_nowait()
                except queue.Empty:
                    break
                if item is not _DONE:
                    yield item
        finally:
            if any(worker.is_alive() for worker in workers):  # gerador fechado no meio (cliente foi embora)
                self.cancel_all.set()
            for worker in workers:
                worker.join(JOIN_SECONDS)
            finished.set()
            watcher.join(JOIN_SECONDS)
        if self.parent_cancel.is_set():
            raise agent_tools.Cancelled("parado")
        return results

    def run_sync(self, entries, emit):
        """Mesmo que `run`, mas para quem não é gerador (a ponte MCP do Claude Code FCC): chama `emit(evento)` para
        cada cartão e devolve os resultados. `Cancelled` sobe como em `run`."""
        generator = self.run(entries)
        try:
            while True:
                emit(next(generator))
        except StopIteration as stop:
            return stop.value
        finally:
            generator.close()

    def _watch(self, finished):
        """Vigia o "Parar": passa o aviso a todos os subagentes e derruba a árvore de cada CLI (só pelos PIDs
        registrados na tag de cada uma). Continua até acabar, porque uma CLI pode nascer no instante do aviso."""
        while not finished.wait(POLL_SECONDS):
            if self.parent_cancel.is_set():
                self.cancel_all.set()
            if self.cancel_all.is_set():
                with self._lock:
                    tags = list(self._tags)
                for tag in tags:
                    procs.kill_tag(tag)

    def _result(self, entry, card, state, text="", reason="", changed=False):
        return {"index": entry["index"], "id": card.id if card else None, "title": entry["title"],
                "backend": card.backend if card else entry.get("backend"), "model": card.model if card else None,
                "state": state, "text": text, "reason": reason, "changed": changed}

    def _worker(self, entry, card, results, position, events):
        def emit():
            event = card.event()
            if event is not None:
                events.put(event)
        changed = False
        try:
            while not self._slots.acquire(timeout=POLL_SECONDS):  # mais de 4 ao mesmo tempo: espera na fila
                if self.cancel_all.is_set():
                    break
            else:
                try:
                    card.start()
                    emit()
                    changed = self._execute(entry, card, emit)
                finally:
                    self._slots.release()
            if card.state == "running":  # parado na fila, sem nunca ter começado
                card.finish("stopped", reason="parado")
        except BaseException as exc:  # noqa: BLE001 - a thread nunca morre calada: o cartão diz o que houve
            log.warning("subagente %s quebrou (%s)", card.id, type(exc).__name__)
            if card.state == "running":
                card.finish("failed", reason=f"erro interno ({type(exc).__name__})")
        finally:
            emit()
            results[position] = self._result(entry, card, card.state, card.text, card.reason, changed)
            events.put(_DONE)

    # ---------------------------------------------------------------- um subagente

    def _tiered(self, backend, entry):
        tier = entry["nivel"] or self.chat.get("tier")
        effort = None if entry["nivel"] else self.chat.get("effort")
        return chain_mod.apply_tier(backend, {"tier": tier, "effort": effort})

    def _chain(self, entry):
        """([(id, Backend)], [(id, motivo)]): quem tenta, em ordem, este subagente."""
        first = entry["backend"]
        base = {**self.chat, "backend": first} if first else self.chat
        chain_list, skipped = chain_mod.chain_for(base, self.config, self.backends)
        if self.mode in ("ask", "edit") and not first:
            chain_list = chain_mod._prefer_tools(chain_list, self.mode)
        return chain_list, skipped

    def _execute(self, entry, card, emit):
        """Roda a cadeia do subagente (como `chain._run`: troca em falha de disponibilidade, pausa, `Parar`) e fecha o
        cartão. Devolve True se ele alterou algo (escrita ou comando)."""
        chain_list, skipped = self._chain(entry)
        if entry["backend"]:
            for backend_id, reason in skipped:
                if backend_id == entry["backend"]:
                    card.note(f"{backend_id} indisponível ({reason}); usando a cadeia do chat")
        tried, carry, changed = [], [], False
        for backend_id, backend in chain_list:
            if self.cancel_all.is_set():
                card.finish("stopped", reason="parado")
                return changed
            if tried and self.clock.expired():
                card.finish("failed", reason="passou o tempo desta mensagem")
                return changed
            backend, picked = self._tiered(backend, entry)
            card.backend, card.model = backend_id, getattr(backend, "model", None)
            if tried:
                card.note(f"troquei para {backend_id}: {tried[-1][1]}")
            emit()
            box = {}
            try:
                done, changed_now = self._attempt(backend, entry, card, carry, emit, box)
            except agent_tools.Cancelled:
                card.finish("stopped", reason="parado")
                return changed
            except Exception as exc:  # noqa: BLE001 - classificada logo abaixo
                reason = chain_mod._clean(exc)
                if self.cancel_all.is_set():
                    card.finish("stopped", reason="parado")
                    return changed
                if box.get("session") is not None:
                    carry = list(box["session"].steps)
                if not chain_mod._switchable(exc):
                    card.finish("failed", reason=f"{backend_id}: {reason}")
                    return changed
                if not backends_mod.is_per_request(exc, backend_id):
                    chain_mod._pause(backend)
                log.info("chat %s: subagente %s: %s indisponível (%s)", self.chat_id, card.id, backend_id, reason)
                tried.append((backend_id, reason))
                continue
            changed = changed or changed_now
            card.model = done.get("model") or card.model
            card.finish("done", text=done["text"])
            return changed
        message, _retry = chain_mod._exhausted(tried, skipped, self.backends)
        card.finish("failed", reason=message)
        return changed

    def _attempt(self, backend, entry, card, carry, emit, box):
        """Uma tentativa num backend. Devolve (evento `done`, mexeu em algo?); levanta o que o backend levantar (a
        cadeia do subagente decide se troca). `box["session"]` guarda a sessão HTTP, para o resumo da troca."""
        subagent = {"id": card.id, "title": card.title}
        sub_chat = {"id": self.chat_id, "project_dir": self.chat.get("project_dir"), "mode": self.mode, "messages": [],
                    "cli_session": {}, "_run_tag": f"{self.chat_id}#{card.id}", "_subagent": subagent, "_no_agent": True}
        instruction = entry["instruction"]
        if carry:
            instruction = agent_tools.handoff_note(carry, "o backend anterior deste subagente") + "\n\n" + instruction
        session, system = None, SUB_PROMPT
        if backend.kind == "http":
            approver = self.approver_for(subagent, self.cancel_all, backend.id)
            session, why = chain_mod._session_for(sub_chat, backend, self.mode, self.chat_id, self.config, approver,
                                                  self.cancel_all, self.clock)
            box["session"] = session
            if session is not None:
                system = agent_tools.compose_system(SUB_PROMPT, session.system_prompt())
            else:
                card.note(NO_TOOLS_STEP)
                system = agent_tools.compose_system(SUB_PROMPT, agent_tools.NO_TOOLS_PROMPT)
            stream = (backend.send(sub_chat, instruction, system, agent=session) if session is not None
                      else backend.send(sub_chat, instruction, system))
        else:
            stream = backend.send(sub_chat, instruction, system)
        tag = sub_chat["_run_tag"]
        with self._lock:
            self._tags.add(tag)
        done, changed = None, False
        try:
            for item in stream:
                if self.cancel_all.is_set():
                    raise agent_tools.Cancelled("parado")
                kind = item.get("type")
                if kind == "status":
                    if item.get("phase") == "ferramenta" and item.get("detail"):
                        card.begin_step(str(item["detail"]))
                    elif item.get("phase") == "aguardando":
                        card.step = "esperando o modelo"
                    emit()
                elif kind == "tool":
                    if "summary" in item:      # laço HTTP: o passo já foi anunciado, aqui vem o resultado
                        detail = str(item.get("detail") or "")
                        card.end_step(not detail.startswith("recusado:") and "tempo esgotado" not in str(item["summary"]))
                    else:                      # agente de CLI: o evento chega quando o passo começa
                        label = chain_mod.event_label(item, self.chat.get("project_dir"))
                        card.begin_step(label)
                        changed = changed or label.startswith(EDIT_LABELS)
                    emit()
                elif kind == "done":
                    done = item
        finally:
            with self._lock:
                self._tags.discard(tag)
            close = getattr(stream, "close", None)
            if close is not None:
                close()
        if self.cancel_all.is_set():
            raise agent_tools.Cancelled("parado")
        if done is None:
            raise RuntimeError("o backend terminou sem resposta")
        if not str(done.get("text", "")).strip():
            raise RuntimeError("resposta em branco; resultado descartado")
        return done, changed or bool(session is not None and session.changed)

    # ---------------------------------------------------------------- o que volta ao modelo

    def format(self, results, limit_chars):
        """Texto único para o modelo principal: por subagente, título, `backend · modelo`, estado e o texto final (cortado
        a uma parte justa do teto de resultado) ou o motivo da falha. Um que falhou não esconde os outros."""
        share = max(MIN_SHARE_CHARS, limit_chars // max(1, len(results)))
        blocks = []
        for r in results:
            who = " · ".join(part for part in (r.get("backend"), r.get("model")) if part) or "sem backend"
            body = r["text"] if r["state"] == "done" else (r["reason"] or STATE_TEXT.get(r["state"], r["state"]))
            if len(body) > share:
                body = body[:share] + "\n[… cortado para caber no limite]"
            blocks.append(f"[{r['index']}] «{r['title']}» ({who}) — {STATE_TEXT.get(r['state'], r['state'])}\n{body}")
        done = sum(1 for r in results if r["state"] == "done")
        head = f"Resultado de {len(results)} subagente(s): {done} terminaram."
        return head + "\n\n" + "\n\n".join(blocks)


# ---------------------------------------------------------------- ponte do Claude Code FCC

def bridge_emitter(chat_id, save_seconds=SAVE_SECONDS, clock=time.monotonic):
    """`emit(evento)` para `Delegator.run_sync` quando os cartões não passam pelo gerador da cadeia (a ponte MCP do
    Claude Code FCC): escreve no stream do pedido e grava no chat (terminal sempre, "rodando" a cada `save_seconds`)."""
    saved = {}

    def emit(event):
        approval.registry.emit(chat_id, event)
        if event.get("state") == "running":
            if clock() - saved.get(event["id"], -save_seconds) < save_seconds:
                return
            saved[event["id"]] = clock()
        try:
            chats.upsert_subagent(chat_id, event)
        except chats.ChatNotFound:
            raise
        except Exception as exc:  # noqa: BLE001 - a tela já recebeu o cartão
            log.warning("subagente não gravado em %s: %s", chat_id, chain_mod._clean(exc))
    return emit
