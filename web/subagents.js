/* Cartão de subagente (Épico 10, decisão 5.7): funções puras, sem DOM. Carregado antes do app.js (window.CockpitSubagents)
   e testado no node (tests/js/subagents.test.js).

   O MESMO cartão serve os subagentes nativos do Claude Code (Story 10.3) e os do cockpit (`delegar`, Story 10.4): quem
   emite só precisa mandar eventos do stream
     {type:"subagent", id, parent, title, backend, model, state:"running|done|failed|stopped", step, since,
      steps:[{label, ok}], text?, reason?, elapsed_ms?, background?}
   O evento é o retrato inteiro do cartão (a tela troca o cartão pelo `id`). `since` = epoch em segundos do início;
   `steps[].ok` = true (✓) | false (✗) | null (em andamento); `text` = resposta final; `reason` = por que falhou/parou.
   O mesmo formato é gravado em `chat.events` (tipo "subagent") e redesenhado ao reabrir o chat. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitSubagents = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const STATES = ["running", "done", "failed", "stopped"];
  const STATE_LABEL = { running: "rodando", done: "terminou", failed: "falhou", stopped: "parado" };
  const MAX_STEPS = 40;

  function str(value, max) {
    if (typeof value !== "string") return "";
    return max ? value.slice(0, max) : value;
  }

  function isTerminal(state) {
    return state === "done" || state === "failed" || state === "stopped";
  }

  // Evento (ou item de chat.events) -> cartão limpo; null se não tem `id`. Estado desconhecido vira "failed" (nunca "rodando").
  function normalize(ev) {
    if (!ev || typeof ev !== "object" || typeof ev.id !== "string" || !ev.id) return null;
    const steps = (Array.isArray(ev.steps) ? ev.steps : [])
      .filter((s) => s && typeof s === "object")
      .map((s) => ({ label: str(s.label, 200), ok: typeof s.ok === "boolean" ? s.ok : null }))
      .slice(-MAX_STEPS);
    return {
      id: ev.id,
      parent: typeof ev.parent === "string" && ev.parent ? ev.parent : null,
      title: str(ev.title, 120) || "subagente",
      backend: str(ev.backend, 80),
      model: str(ev.model, 120),
      state: STATES.includes(ev.state) ? ev.state : "failed",
      step: str(ev.step, 200),
      since: typeof ev.since === "number" && Number.isFinite(ev.since) ? ev.since : null,
      steps,
      text: str(ev.text, 20000),
      reason: str(ev.reason, 300),
      elapsedMs: typeof ev.elapsed_ms === "number" && ev.elapsed_ms >= 0 ? ev.elapsed_ms : null,
      background: ev.background === true,
    };
  }

  // Atualiza o cartão `prev` (ou cria) com o evento; um evento "rodando" atrasado nunca reabre cartão que já terminou.
  function merge(prev, ev) {
    const next = normalize(ev);
    if (!next) return prev || null;
    if (prev && isTerminal(prev.state) && !isTerminal(next.state)) return prev;
    return next;
  }

  function runningCount(cards) {
    let n = 0;
    for (const card of cards) if (card && card.state === "running") n += 1;
    return n;
  }

  // topo do chat: "1 subagente rodando" / "2 subagentes rodando"; vazio quando nenhum roda
  function headline(n) {
    if (!(n > 0)) return "";
    return n + (n === 1 ? " subagente" : " subagentes") + " rodando";
  }

  function stateLabel(state) {
    return STATE_LABEL[state] || STATE_LABEL.failed;
  }

  // "Claude Code · claude-sonnet-5-5"; modelo ainda desconhecido (o Claude Code escolhe e só mostra na 1ª mensagem do subagente)
  function metaLine(card, backendLabel) {
    const parts = [backendLabel || card.backend || "subagente", card.model || "(subagente)"];
    if (card.background) parts.push("segundo plano");
    return parts.join(" · ");
  }

  function fmtSecs(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    return s < 60 ? s + " s" : Math.floor(s / 60) + " min " + String(s % 60).padStart(2, "0") + " s";
  }

  // rodando: tempo correndo desde `since`; terminado: o tempo que ele levou
  function timeText(card, nowSeconds) {
    if (card.state === "running") return card.since ? fmtSecs(nowSeconds - card.since) : "";
    if (card.elapsedMs === null) return "";
    return card.elapsedMs < 1000 ? "<1 s" : fmtSecs(card.elapsedMs / 1000);
  }

  // passo atual ("lendo prd.md"): só enquanto roda
  function stepText(card) {
    if (card.state !== "running") return "";
    return card.step || "começando…";
  }

  const MARK = { true: "✓", false: "✗", null: "…" };

  // lista de passos para o corpo do cartão: [{mark, label, ok}]; o passo sem resultado de um cartão que já acabou não fica "…"
  function stepRows(card) {
    return card.steps.map((s) => ({
      mark: s.ok === null && card.state !== "running" ? "·" : MARK[String(s.ok)],
      label: s.label,
      ok: s.ok,
    }));
  }

  // a resposta do corpo: o texto final, ou por que não houve
  function answerText(card) {
    if (card.text) return card.text;
    if (card.state === "running") return "ainda trabalhando…";
    if (card.state === "done") return "terminou sem texto de resposta.";
    return card.reason || (card.state === "stopped" ? "parado antes do fim." : "falhou.");
  }

  // Cartão gravado como "rodando": só vale se o chat ainda está rodando no servidor; se não, o servidor morreu no meio e o
  // cartão aparece como "parado".
  function settleEvent(ev, chatRunning) {
    if (!ev || ev.state !== "running" || chatRunning === true) return ev;
    return { ...ev, state: "stopped", reason: ev.reason || "o servidor parou antes do fim deste subagente" };
  }

  // chat.events -> cartões gravados (na ordem); `chatRunning` = o chat ainda responde no servidor
  function fromEvents(events, chatRunning) {
    const out = [];
    for (const ev of Array.isArray(events) ? events : []) {
      if (!ev || ev.type !== "subagent") continue;
      const card = normalize(settleEvent(ev, chatRunning));
      if (card) out.push(card);
    }
    return out;
  }

  return { STATES, isTerminal, normalize, merge, runningCount, headline, stateLabel, metaLine, fmtSecs, timeText, stepText, stepRows, answerText, settleEvent, fromEvents };
});
