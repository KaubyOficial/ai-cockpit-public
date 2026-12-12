"""Passagem de contexto entre backends (Story 2.4, EPIC-02 §4.5).

Quem já vê a conversa inteira e quem não vê:

- Backend HTTP: recebe `chat["messages"]` inteiro a cada chamada (`backends.history_of`).
  O histórico JÁ É o contexto; mandar o resumo também duplicaria tudo. Para ele a troca só
  gera o aviso `handoff` (`via = "history"`).
- Passos de ferramenta (Story 9.6): a resposta gravada leva `tools` (o que editou/executou) e o
  resumo para um CLI que entra mostra isso ao lado da fala; dentro de UM pedido, o que o backend
  anterior já fez vai na frente da mensagem do seguinte (ver `chain.py`).
- Backend de CLI (`claude_code`, `codex`, `claude_code_fcc`): só vê a própria sessão. Ao
  entrar (outro backend falou antes, ou ele volta depois de outros falarem) recebe um
  resumo do que a sessão dele NÃO viu, na frente da mensagem do usuário (`via = "prompt"`).
  Vai no prompt e não no system prompt de propósito: o prompt fica gravado na sessão do
  CLI e as mensagens seguintes ainda o enxergam; o system prompt do `claude -p` vale só
  para aquela chamada.

O que cada sessão de CLI já viu sai do próprio chat, sem campo novo para dessincronizar:
a sessão guardada (`cli_session[chave]`) vale até a ÚLTIMA resposta (`role=assistant`) cujo
`backend` é este; tudo depois dela é "não visto". Sem sessão guardada, a conversa toda é
não vista. A sessão antiga continua em `cli_session`, então voltar a ela é só retomá-la.

O resumo (`build_summary`) é uma função pura: as ÚLTIMAS mensagens que cabem no teto
(`handoff_max_chars`, total do texto inclusive moldura), em ordem cronológica, com a marca
"contexto vindo de <backend(s)>". Mensagem antiga que não cabe inteira fica de fora (com
aviso de quantas); a mais nova nunca some: se sozinha passa do teto, perde o COMEÇO dela.
O texto da conversa nunca vai para o log (só id e tamanhos).
"""
from .logsetup import get_logger

DEFAULT_MAX_CHARS = 30000
MIN_MAX_CHARS = 1000  # abaixo disso a moldura quase não deixa espaço para conversa

ROLE_LABELS = {"user": "Usuário", "assistant": "Assistente", "system": "Sistema"}
CUT_MARK = "[…] "

log = get_logger("handoff")


def max_chars(config):
    """`handoff_max_chars` da config efetiva (já validado por `config.py`), ou o padrão."""
    value = (config or {}).get("handoff_max_chars")
    if isinstance(value, bool) or not isinstance(value, int) or value < MIN_MAX_CHARS:
        return DEFAULT_MAX_CHARS
    return value


def is_cli(backend):
    return getattr(backend, "kind", "http") == "cli"


def last_answerer(messages):
    """Id do backend da última resposta do assistente, ou None se ninguém respondeu."""
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("backend"):
            return message["backend"]
    return None


def unseen_by(chat, backend_id, session_key):
    """Mensagens que a sessão de CLI de `backend_id` ainda não viu, em ordem."""
    messages = [m for m in chat.get("messages", []) if isinstance(m, dict)]
    if not (chat.get("cli_session") or {}).get(session_key):
        return messages  # sem sessão guardada: o CLI começa do zero
    seen = 0
    for index, message in enumerate(messages):
        if message.get("role") == "assistant" and message.get("backend") == backend_id:
            seen = index + 1
    return messages[seen:]


def _line(message):
    label = ROLE_LABELS.get(message.get("role"), "Mensagem")
    backend = message.get("backend")
    if message.get("role") == "assistant" and backend:
        label += f" ({backend})"
    line = f"{label}: {str(message.get('content', '')).strip()}"
    notes = message.get("tools")
    if notes and isinstance(notes, list):  # o que essa resposta fez com ferramentas (Story 9.6)
        line += " [ferramentas: " + "; ".join(str(n) for n in notes) + "]"
    return line


def sources_of(messages, target_id=None):
    """Backends que responderam nas `messages`, na ordem em que aparecem (sem `target_id`)."""
    found = []
    for message in messages:
        backend = message.get("backend")
        if (message.get("role") == "assistant" and backend and backend != target_id
                and backend not in found):
            found.append(backend)
    return found


def build_summary(messages, sources, max_chars=DEFAULT_MAX_CHARS):
    """Resumo da conversa para o backend que entra, ou "" se não há nada a resumir.

    `messages` = [{role, content, backend?}] em ordem cronológica; `sources` = ids citados
    em "contexto vindo de". O texto devolvido tem NO MÁXIMO `max_chars` caracteres, moldura
    incluída; as mensagens mais novas têm prioridade e saem em ordem cronológica.
    """
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < MIN_MAX_CHARS:
        raise ValueError(f"max_chars deve ser inteiro >= {MIN_MAX_CHARS}")
    lines = [_line(m) for m in messages if str(m.get("content", "")).strip()]
    if not lines:
        return ""
    origin = ", ".join(sources) if sources else "esta conversa"
    head = (f"[contexto vindo de {origin}: o que foi dito antes de você entrar na conversa. "
            "Use como pano de fundo e responda só à mensagem nova, que vem depois do fim do contexto.]\n")
    tail = "[fim do contexto]"
    omitted_note = "[… {n} mensagem(ns) mais antiga(s) omitida(s)]\n"
    # Reserva para o aviso de omissão (pior caso: 5 dígitos), para o total nunca passar do teto.
    reserve = len(omitted_note.format(n=99999))
    budget = max_chars - len(head) - len(tail) - 1  # 1 = quebra de linha antes do tail
    kept = []
    used = 0
    for position in range(len(lines) - 1, -1, -1):
        line = lines[position]
        cost = len(line) + 1
        room = budget - used - (reserve if position > 0 else 0)
        if cost <= room:
            kept.append(line)
            used += cost
            continue
        if not kept:
            # a mais nova sozinha estoura o teto: fica o FIM dela
            room = budget - used - (reserve if position > 0 else 0) - 1
            keep = max(room - len(CUT_MARK), 0)
            kept.append(CUT_MARK + line[len(line) - keep:] if keep else CUT_MARK.strip())
            used = budget
        break
    omitted = len(lines) - len(kept)
    kept.reverse()
    body = "\n".join(kept) + "\n"
    if omitted:
        body = omitted_note.format(n=omitted) + body
    text = head + body + tail
    return text


class Plan:
    """O que a passagem de contexto faz neste pedido para este backend."""

    def __init__(self, source, target, via, summary="", chars=0):
        self.source = source      # backend que respondeu por último (ou None)
        self.target = target
        self.via = via            # "history" (HTTP) | "prompt" (CLI)
        self.summary = summary    # texto a pôr na frente da mensagem (só "prompt")
        self.chars = chars

    def event(self):
        return {"type": "handoff", "from": self.source, "to": self.target,
                "chars": self.chars, "via": self.via}

    def reason(self):
        return f"{self.chars} caracteres via {self.via}"

    def compose(self, text):
        """Mensagem que o CLI recebe: resumo + mensagem nova (sem resumo = só a mensagem)."""
        return f"{self.summary}\n\n{text}" if self.summary else text


def plan_for(chat, backend, max_chars_=DEFAULT_MAX_CHARS, backends=None):
    """`Plan` ou None se o backend não precisa de nada (mesmo backend que falou por último,
    primeira mensagem, CLI com a sessão em dia, ou HTTP depois de outro HTTP).

    `chat` = o chat SEM a mensagem nova do usuário (a cadeia a acrescenta à parte).
    `backends` ({id: Backend}) diz de que tipo era quem falou por último: HTTP -> HTTP já
    é o fallback de sempre (o histórico vai inteiro, sem aviso extra); só HTTP depois de CLI
    é anunciado, porque a conversa saiu de uma sessão que o HTTP nunca viu por outro meio."""
    messages = chat.get("messages") or []
    source = last_answerer(messages)
    if not messages or source == backend.id:
        return None
    if not is_cli(backend):
        if not is_cli((backends or {}).get(source)):
            return None
        chars = sum(len(str(m.get("content", ""))) for m in messages
                    if m.get("role") in ("user", "assistant"))
        return Plan(source, backend.id, "history", chars=chars)
    pending = unseen_by(chat, backend.id, backend.session_key)
    summary = build_summary(pending, sources_of(pending, backend.id), max_chars_)
    if not summary:
        return None
    return Plan(source, backend.id, "prompt", summary=summary, chars=len(summary))
