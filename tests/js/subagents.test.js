// Unit do cartão de subagente (web/subagents.js). `node tests/js/subagents.test.js`.
// Os eventos de entrada vêm do que o servidor emite (Claude Code: stream real da Story 10.3; `delegar`: Story 10.4).
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const S = require(path.join(__dirname, "..", "..", "web", "subagents.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

const running = {
  type: "subagent", id: "toolu_a", parent: null, title: "Contar linhas de a.txt", backend: "claude_code",
  model: "claude-sonnet-5-5", state: "running", step: "Running wc -l", since: 100,
  steps: [{ label: "Glob w", ok: true }, { label: "Bash wc -l", ok: null }],
};

test("normalize: campos do contrato e valores defensivos", () => {
  const card = S.normalize(running);
  assert.equal(card.id, "toolu_a");
  assert.equal(card.title, "Contar linhas de a.txt");
  assert.equal(card.state, "running");
  assert.equal(card.elapsedMs, null);
  assert.equal(card.background, false);
  assert.deepEqual(card.steps, [{ label: "Glob w", ok: true }, { label: "Bash wc -l", ok: null }]);
  assert.equal(S.normalize(null), null);
  assert.equal(S.normalize({ title: "sem id" }), null);
  assert.equal(S.normalize({ id: "" }), null);
  const odd = S.normalize({ id: "x", state: "inventado", title: 5, steps: [null, { label: "a", ok: "sim" }, "x"], since: "ontem" });
  assert.equal(odd.state, "failed");                       // estado estranho nunca fica "rodando"
  assert.equal(odd.title, "subagente");
  assert.deepEqual(odd.steps, [{ label: "a", ok: null }]);
  assert.equal(odd.since, null);
  assert.equal(S.normalize({ id: "y", steps: Array.from({ length: 70 }, (_, i) => ({ label: "p" + i, ok: true })) }).steps.length, 40);
});

test("merge: o evento troca o cartão pelo id e evento atrasado não reabre cartão terminado", () => {
  let card = S.merge(null, running);
  assert.equal(card.state, "running");
  card = S.merge(card, { ...running, state: "done", text: "3 linhas", elapsed_ms: 7290 });
  assert.equal(card.state, "done");
  assert.equal(card.text, "3 linhas");
  const late = S.merge(card, running);                       // um "rodando" que chegou depois do fim
  assert.equal(late.state, "done");
  assert.equal(late, card);
  assert.equal(S.merge(card, { nada: 1 }), card);
});

test("topo do chat: singular, plural e vazio", () => {
  assert.equal(S.headline(0), "");
  assert.equal(S.headline(1), "1 subagente rodando");
  assert.equal(S.headline(2), "2 subagentes rodando");
  const cards = [running, { ...running, id: "b", state: "done" }, { ...running, id: "c" }].map((e) => S.normalize(e));
  assert.equal(S.runningCount(cards), 2);
  assert.equal(S.headline(S.runningCount(cards)), "2 subagentes rodando");
  assert.equal(S.runningCount([]), 0);
});

test("estado, backend · modelo e passo atual", () => {
  assert.deepEqual(["running", "done", "failed", "stopped", "?"].map(S.stateLabel), ["rodando", "terminou", "falhou", "parado", "falhou"]);
  const card = S.normalize(running);
  assert.equal(S.metaLine(card, "Claude Code"), "Claude Code · claude-sonnet-5-5");
  assert.equal(S.metaLine(S.normalize({ ...running, model: null, background: true }), "Claude Code"), "Claude Code · (subagente) · segundo plano");
  assert.equal(S.metaLine(S.normalize({ ...running, backend: "gemini" }), ""), "gemini · claude-sonnet-5-5");
  assert.equal(S.stepText(card), "Running wc -l");
  assert.equal(S.stepText(S.normalize({ ...running, step: "" })), "começando…");
  assert.equal(S.stepText(S.normalize({ ...running, state: "done" })), "");
});

test("tempo: correndo enquanto roda, fixo depois", () => {
  assert.equal(S.timeText(S.normalize(running), 103.9), "3 s");
  assert.equal(S.timeText(S.normalize(running), 165), "1 min 05 s");
  assert.equal(S.timeText(S.normalize(running), 50), "0 s");
  assert.equal(S.timeText(S.normalize({ ...running, state: "done", elapsed_ms: 8772 }), 999), "8 s");
  assert.equal(S.timeText(S.normalize({ ...running, state: "done", elapsed_ms: 400 }), 999), "<1 s");
  assert.equal(S.timeText(S.normalize({ ...running, state: "stopped" }), 999), "");
  assert.equal(S.timeText(S.normalize({ ...running, since: undefined }), 999), "");
});

test("passos e resposta que o clique abre", () => {
  const rows = S.stepRows(S.normalize({ ...running, steps: [{ label: "a", ok: true }, { label: "b", ok: false }, { label: "c", ok: null }] }));
  assert.deepEqual(rows.map((r) => r.mark), ["✓", "✗", "…"]);
  const finished = S.stepRows(S.normalize({ ...running, state: "stopped", steps: [{ label: "c", ok: null }] }));
  assert.equal(finished[0].mark, "·");
  assert.equal(S.answerText(S.normalize({ ...running, state: "done", text: "feito" })), "feito");
  assert.equal(S.answerText(S.normalize(running)), "ainda trabalhando…");
  assert.equal(S.answerText(S.normalize({ ...running, state: "done" })), "terminou sem texto de resposta.");
  assert.equal(S.answerText(S.normalize({ ...running, state: "failed", reason: "status: failed" })), "status: failed");
  assert.equal(S.answerText(S.normalize({ ...running, state: "stopped" })), "parado antes do fim.");
});

test("chat.events: só os cartões gravados, na ordem, ignorando o resto", () => {
  const events = [
    { ts: "1", type: "fallback", from: "a", to: "b", reason: "x" },
    { ts: "2", type: "subagent", id: "s1", title: "Um", state: "done", steps: [] },
    { ts: "3", type: "error", reason: "z" },
    { ts: "4", type: "subagent", id: "s2", title: "Dois", state: "stopped" },
    { ts: "5", type: "subagent", title: "sem id" },
  ];
  assert.deepEqual(S.fromEvents(events).map((c) => [c.id, c.state]), [["s1", "done"], ["s2", "stopped"]]);
  assert.deepEqual(S.fromEvents(undefined), []);
});

test("reabrir com a resposta rodando mostra o cartão rodando; sem servidor rodando, o que sobrou vira parado", () => {
  const saved = [{ ts: "1", type: "subagent", id: "r1", title: "Lendo", state: "running", step: "Read prd.md", since: 50, steps: [] },
    { ts: "2", type: "subagent", id: "d1", title: "Pronto", state: "done", steps: [] }];
  const live = S.fromEvents(saved, true);
  assert.deepEqual(live.map((c) => c.state), ["running", "done"]);
  assert.equal(S.stepText(live[0]), "Read prd.md");
  assert.equal(S.headline(S.runningCount(live)), "1 subagente rodando");
  const dead = S.fromEvents(saved, false);
  assert.deepEqual(dead.map((c) => c.state), ["stopped", "done"]);
  assert.match(dead[0].reason, /servidor parou/);
  assert.equal(S.runningCount(dead), 0);
  assert.equal(S.fromEvents(saved).filter((c) => c.state === "running").length, 0); // sem informação = não está rodando
  assert.equal(S.settleEvent(saved[1], false), saved[1]);
});

test("reabrir: o evento gravado por chats.upsert_subagent vira cartão completo", () => {
  // forma gravada para o cartão "b.txt" do stream `edit_parallel` (valores do spike 10.3)
  const saved = {
    ts: "2026-11-12T03:43:00.000+00:00", type: "subagent", id: "toolu_01JFJ4HtRLUXkE1EjdujKgxP", parent: null,
    title: "Contar linhas de b.txt", backend: "claude_code", model: "claude-sonnet-5-5", state: "done", step: "Bash f=...",
    since: 1794454858.3, steps: [{ label: "PowerShell $p=...", ok: false }, { label: "Bash f=...", ok: true }],
    text: "b.txt tem 2 linhas.", elapsed_ms: 8772,
  };
  const [card] = S.fromEvents([saved]);
  assert.equal(S.stateLabel(card.state), "terminou");
  assert.equal(S.metaLine(card, "Claude Code"), "Claude Code · claude-sonnet-5-5");
  assert.equal(S.timeText(card, 0), "8 s");
  assert.deepEqual(S.stepRows(card).map((r) => r.mark), ["✗", "✓"]);
  assert.equal(S.answerText(card), "b.txt tem 2 linhas.");
});

test("index.html carrega subagents.js antes do app.js", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "..", "web", "index.html"), "utf8");
  assert.ok(html.indexOf("subagents.js") > 0 && html.indexOf("subagents.js") < html.indexOf("app.js"));
});

let failed = 0;
for (const [name, fn] of tests) {
  try {
    fn();
    console.log("ok   " + name);
  } catch (err) {
    failed += 1;
    console.log("FAIL " + name + "\n" + (err && err.stack ? err.stack : err));
  }
}
console.log(tests.length - failed + "/" + tests.length + " passou");
process.exit(failed ? 1 : 0);
