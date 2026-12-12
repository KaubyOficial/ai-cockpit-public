"""Pedidos de permissão ao dono (Épico 09, Story 9.7): "pode editar pedindo".

Um só registro em memória (`registry`) serve os DOIS caminhos que pedem permissão:

- backend HTTP (laço de `agent_tools`): o `approver` do pedido chama `registry.ask(...)` na própria
  thread do stream, que fica parada até o dono responder;
- Claude Code: `--permission-prompt-tool` aponta para a ponte MCP `approval_bridge.py` (processo
  filho do `claude`), que faz POST em `/api/approval/bridge` do servidor do cockpit com um TOKEN por
  execução; a thread do POST chama o mesmo `registry.ask(...)`.

O cartão chega ao navegador como evento SSE `{"type":"approval","id","action","kind","target","detail",
"diff","backend","title"}` (escrito pelo `sink` do chat, que o servidor liga ao stream do pedido) e a
resposta volta por `POST /api/chats/<id>/approval {id, answer}` (`allow` | `allow_always` | `deny`).
Enquanto espera, o stream mostra `status` com `phase: "aprovacao"`.

Regras (decisão 5.5): ler nunca pede; escrever, editar, mover, apagar e rodar comando pedem;
"permitir sempre" vale por TIPO de ação (`kind`: editar = write+edit, mover, apagar, comando, outra) até
fechar o chat, só em memória (nunca vai ao disco). Sem tela (nenhum `sink`) NINGUÉM é liberado: nega.
Parar, cliente que some e chat fechado negam o que estiver aberto e não deixam thread presa.

Subagentes (Épico 10, Story 10.3): o pedido de um subagente do Claude Code chega à ponte SEM dizer quem é
(só `{tool_name, input, tool_use_id}`), então o cartão sabe o nome dele por este caminho: o parser do stream
(`cli_backends._StreamParser`) anota cada `tool_use` visto (`note_tool`: id da ferramenta -> subagente ou
"é do agente principal") e o `ask` procura o `tool_use_id` do pedido ali (a ponte manda o id no corpo do POST e
`server._approval_bridge` o passa ao `ask`). Se o stream
ainda não mostrou aquele `tool_use` (a ordem de chegada não foi medida), espera um instante curto
(`SUBAGENT_WAIT_SECONDS`); passou o prazo, o cartão sai com o texto genérico. Nunca trava o pedido.
Quem abre subagentes por conta própria (Story 10.4, `delegar`) passa `subagent={"id","title"}` direto ao `ask`; um
subagente de CLI (Claude Code/Codex chamado pelo `delegar`) leva o nome dele no TOKEN da ponte (`issue_token(...,
subagent=...)`), e o servidor o repassa ao `ask`. O token da ponte do `delegar` do Claude Code FCC (`delegate_bridge.py`)
leva o `Delegator` do pedido (`issue_token(..., delegator=...)`).
"""
import collections
import difflib
import json
import os
import secrets
import threading
import time

from .logsetup import get_logger

log = get_logger("approval")

ANSWERS = ("allow", "allow_always", "deny")
KIND_OF = {"write": "edit", "edit": "edit", "move": "move", "delete": "delete", "command": "command"}
VERBS = {"write": "criar/substituir", "edit": "editar", "move": "mover", "delete": "apagar",
         "command": "rodar um comando", "tool": "usar"}
DIFF_CHARS = 6000
POLL_SECONDS = 0.2
SUBAGENT_WAIT_SECONDS = 1.5
SUBAGENT_POLL_SECONDS = 0.05
TOOL_NOTES_MAX = 500          # `tool_use` lembrados por chat (os mais recentes)
BRIDGE_SERVER = "cockpit_approval"
BRIDGE_TOOL = "approve"
BRIDGE_TOOL_FULL = f"mcp__{BRIDGE_SERVER}__{BRIDGE_TOOL}"
DELEGATE_SERVER = "cockpit_delegate"          # ponte MCP do `delegar` (Story 10.4, Claude Code FCC)
DELEGATE_TOOL_FULL = f"mcp__{DELEGATE_SERVER}__delegar"


class ApprovalError(Exception):
    """Resposta a um pedido que não existe, é de outro chat ou já foi respondido (`status` = HTTP)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class _Pending:
    def __init__(self, chat_id, action, target, detail, diff, backend, subagent=None):
        self.id = secrets.token_hex(8)
        self.subagent = subagent  # {"id", "title"} do subagente que pediu, ou None (agente principal)
        self.chat_id = chat_id
        self.action, self.target, self.detail, self.diff, self.backend = action, target, detail, diff, backend
        self.kind = KIND_OF.get(action, "other")
        self.answer = None
        self.event = threading.Event()
        self.since = time.time()

    def public(self):
        verb = VERBS.get(self.action, "usar")
        who = f"subagente «{self.subagent['title']}»" if self.subagent else self.backend
        title = (f"{who} quer {verb} {self.target}" if self.target
                 else f"{who} quer {verb}: {self.detail}")
        event = {"type": "approval", "id": self.id, "action": self.action, "kind": self.kind,
                 "target": self.target, "detail": self.detail, "diff": self.diff,
                 "backend": self.backend, "title": title, "since": self.since}
        if self.subagent:
            event["subagent"] = dict(self.subagent)
        return event


class Registry:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}      # id -> _Pending
        self._always = {}       # chat_id -> {kind}
        self._sinks = {}        # chat_id -> callable(event)
        self._tokens = {}       # token -> chat_id
        self._token_info = {}   # token -> {"subagent": {...}|None, "delegator": Delegator|None}
        self._tools = {}        # chat_id -> OrderedDict(tool_use_id -> {"id","title"} | None): quem usa cada ferramenta
        self.server_url = None

    # ---- ligação com o servidor

    def set_server_url(self, url):
        self.server_url = url

    def attach(self, chat_id, sink):
        with self._lock:
            self._sinks[chat_id] = sink

    def issue_token(self, chat_id, subagent=None, delegator=None):
        """Token de UMA ponte (permissão ou `delegar`) deste pedido. `subagent` = {"id","title"} quando a CLI que
        usa a ponte é um subagente do cockpit; `delegator` = quem atende o `delegar` da ponte."""
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._tokens[token] = chat_id
            if subagent or delegator is not None:
                self._token_info[token] = {"subagent": dict(subagent) if subagent else None, "delegator": delegator}
        return token

    def chat_for_token(self, token):
        with self._lock:
            return self._tokens.get(token) if isinstance(token, str) else None

    def token_info(self, token):
        """{"subagent", "delegator"} do token (ambos None se é o do agente principal)."""
        with self._lock:
            info = self._token_info.get(token) if isinstance(token, str) else None
        return dict(info) if info else {"subagent": None, "delegator": None}

    def emit(self, chat_id, event):
        """Escreve um evento no stream do pedido (de qualquer thread). False se não há stream ou ele quebrou."""
        with self._lock:
            sink = self._sinks.get(chat_id)
        if sink is None:
            return False
        try:
            sink(event)
        except Exception:  # noqa: BLE001 - cliente foi embora: o pedido inteiro já está parando
            return False
        return True

    # ---- quem usa cada ferramenta (subagentes do Claude Code)

    def note_tool(self, chat_id, tool_use_id, subagent=None):
        """O parser viu o `tool_use` `tool_use_id`: de um subagente (`{"id","title"}`) ou do agente principal (None)."""
        if not chat_id or not isinstance(tool_use_id, str) or not tool_use_id:
            return
        with self._lock:
            notes = self._tools.setdefault(chat_id, collections.OrderedDict())
            notes[tool_use_id] = dict(subagent) if subagent else None
            while len(notes) > TOOL_NOTES_MAX:
                notes.popitem(last=False)

    def _tool_owner(self, chat_id, tool_use_id):
        """(visto, subagente): `visto` False = o stream ainda não trouxe esse `tool_use`."""
        with self._lock:
            notes = self._tools.get(chat_id) or {}
            return (tool_use_id in notes), notes.get(tool_use_id)

    def _resolve_subagent(self, chat_id, tool_use_id):
        deadline = time.monotonic() + SUBAGENT_WAIT_SECONDS
        while True:
            seen, owner = self._tool_owner(chat_id, tool_use_id)
            if seen or time.monotonic() >= deadline:
                return owner
            time.sleep(SUBAGENT_POLL_SECONDS)

    def end_request(self, chat_id):
        """Fim do pedido (ou "Parar"): nega o que ficou aberto, desliga o stream e invalida os tokens do chat.
        O "permitir sempre" continua até `close_chat`."""
        self.cancel_chat(chat_id)
        with self._lock:
            self._sinks.pop(chat_id, None)
            for token in [t for t, c in self._tokens.items() if c == chat_id]:
                del self._tokens[token]
                self._token_info.pop(token, None)
            self._tools.pop(chat_id, None)

    def close_chat(self, chat_id):
        """Chat fechado/apagado: nega pedidos abertos e esquece "permitir sempre" e tokens."""
        self.end_request(chat_id)
        with self._lock:
            self._always.pop(chat_id, None)

    def cancel_chat(self, chat_id):
        with self._lock:
            victims = [p for p in self._pending.values() if p.chat_id == chat_id]
        for pending in victims:
            self._resolve(pending, "deny")
        return len(victims)

    # ---- consulta

    def pending_for(self, chat_id):
        """Cartões abertos do chat (a tela os redesenha depois de recarregar a página)."""
        with self._lock:
            return [p.public() for p in self._pending.values() if p.chat_id == chat_id and not p.event.is_set()]

    def always_for(self, chat_id):
        with self._lock:
            return sorted(self._always.get(chat_id, ()))

    # ---- pedir / responder

    def _resolve(self, pending, answer):
        with self._lock:
            if pending.event.is_set():
                return False
            pending.answer = answer
            pending.event.set()
            return True

    def ask(self, chat_id, action, target, detail, diff="", *, cancel=None, backend="", subagent=None,
            tool_use_id=None):
        """Bloqueia até o dono responder. Devolve "allow", "allow_always" ou "deny".

        `subagent` = {"id","title"} dá o nome do subagente ao cartão; sem ele, `tool_use_id` é procurado entre as ferramentas que o stream já mostrou."""
        kind = KIND_OF.get(action, "other")
        with self._lock:
            if kind in self._always.get(chat_id, ()):
                return "allow"
            sink = self._sinks.get(chat_id)
        if sink is None:
            log.warning("chat %s: pedido de permissão sem tela para responder; negado", chat_id)
            return "deny"
        if subagent is None and tool_use_id:
            subagent = self._resolve_subagent(chat_id, tool_use_id)
        pending = _Pending(chat_id, action, target or "", str(detail or "")[:4000], str(diff or "")[:DIFF_CHARS], backend,
                           subagent)
        with self._lock:
            self._pending[pending.id] = pending
        try:
            try:
                sink(pending.public())
                sink({"type": "status", "phase": "aprovacao", "detail": pending.public()["title"], "since": time.time()})
            except Exception:  # noqa: BLE001 - cliente foi embora (OSError) ou o stream quebrou: ninguém vai responder
                return "deny"
            while not pending.event.wait(POLL_SECONDS):
                if cancel is not None and cancel.is_set():
                    self._resolve(pending, "deny")
            answer = pending.answer or "deny"
            if answer == "allow_always":
                with self._lock:
                    self._always.setdefault(chat_id, set()).add(kind)
            if answer != "deny":
                try:  # a tela sai de "aguardando você" e volta ao passo
                    sink({"type": "status", "phase": "ferramenta", "detail": pending.detail[:200] or pending.target,
                          "since": time.time()})
                except Exception:  # noqa: BLE001
                    pass
            return answer
        finally:
            with self._lock:
                self._pending.pop(pending.id, None)

    def answer(self, chat_id, approval_id, answer):
        """POST do dono. ApprovalError(400/404/409) se a resposta não vale; nada muda nesses casos."""
        if answer not in ANSWERS:
            raise ApprovalError(400, "answer deve ser allow, allow_always ou deny")
        with self._lock:
            pending = self._pending.get(approval_id) if isinstance(approval_id, str) else None
        if pending is None or pending.chat_id != chat_id:
            raise ApprovalError(404, "pedido não existe (já respondido, parado ou de outro chat)")
        if not self._resolve(pending, answer):
            raise ApprovalError(409, "pedido já respondido")
        return answer

    def approver_for(self, chat_id, cancel, backend_id, subagent=None):
        """O `approver(action, target, detail, diff)` que o laço HTTP (`agent_tools.Session`) usa em `ask`.
        `subagent` = {"id","title"}: o cartão diz "subagente «título» quer …" (Story 10.4)."""
        def approver(action, target, detail, diff):
            return self.ask(chat_id, action, target, detail, diff, cancel=cancel, backend=backend_id, subagent=subagent)
        return approver


registry = Registry()


# ---------------------------------------------------------------- ferramentas do Claude Code -> pedido

def _unified(label, old, new):
    lines = difflib.unified_diff(str(old).splitlines(), str(new).splitlines(), f"a/{label}", f"b/{label}",
                                 lineterm="", n=2)
    return "\n".join(lines)[:DIFF_CHARS]


def describe_claude_tool(tool_name, tool_input, project_dir=None):
    """(action, target, detail, diff) do pedido de uma ferramenta do Claude Code."""
    args = tool_input if isinstance(tool_input, dict) else {}
    path = args.get("file_path") or args.get("notebook_path") or args.get("path") or ""
    shown = str(path)
    if project_dir and shown:
        try:
            rel = os.path.relpath(shown, project_dir)
            if not rel.startswith(".."):
                shown = rel.replace("\\", "/")
        except ValueError:
            pass
    if tool_name == "Write":
        content = str(args.get("content") or "")
        old = ""
        creating = True
        try:
            with open(path, "r", encoding="utf-8") as handle:
                old, creating = handle.read(), False
        except (OSError, ValueError):
            pass
        diff = _unified(shown, old, content) if not creating else content[:DIFF_CHARS]
        return "write", shown, f"{'criar' if creating else 'substituir'} {shown} ({len(content.splitlines())} linhas)", diff
    if tool_name == "Edit":
        return "edit", shown, f"editar {shown}", _unified(shown, args.get("old_string") or "", args.get("new_string") or "")
    if tool_name == "MultiEdit":
        edits = args.get("edits") if isinstance(args.get("edits"), list) else []
        diff = "\n".join(_unified(shown, e.get("old_string") or "", e.get("new_string") or "")
                         for e in edits if isinstance(e, dict))[:DIFF_CHARS]
        return "edit", shown, f"editar {shown} ({len(edits)} trechos)", diff
    if tool_name == "NotebookEdit":
        return "edit", shown, f"editar o notebook {shown}", str(args.get("new_source") or "")[:DIFF_CHARS]
    if tool_name == "Bash":
        command = str(args.get("command") or "")
        return "command", "", command, command
    summary = json.dumps(args, ensure_ascii=False)[:1000]
    return "tool", str(tool_name), f"{tool_name} {summary}", ""
