// Unit do seletor de nível (web/models.js). `node tests/js/models.test.js`.
// Os dados de entrada têm o formato de GET /api/models (cockpit/models.py: tier_options).
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require(path.join(__dirname, "..", "..", "web", "models.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

const opt = (tier, model, label, extra) => Object.assign({
  tier, model, effort: null, label, ok: true, why: null, permanent: null, checked_at: "2026-11-12T10:00:00-03:00", selectable: true,
}, extra || {});

const models = {
  claude_code: [
    opt("simples", "claude-haiku-5-5", "Haiku 5.5"), opt("dia", "claude-sonnet-5-5", "Sonnet 5.5"),
    opt("parrudo", "claude-opus-5-5", "Opus 5.5"), opt("inteligente", "claude-fable-5-2", "Fable 5.2"),
  ],
  nvidia: [
    opt("simples", "nvidia/a", "nemotron lightning"),
    opt("dia", "nvidia/b", "nemotron super", { ok: false, why: "404 modelo não encontrado para esta conta", permanent: true, selectable: false }),
    opt("parrudo", "moonshotai/kimi-k2.6", "kimi-k2.6", { ok: false, why: "404", permanent: true, selectable: false }),
    opt("inteligente", "nvidia/c", "nemotron ultra"),
  ],
  groq: [opt("simples", "g/20", "gpt-oss-20b"), opt("dia", "g/120", "gpt-oss-120b"), opt("parrudo", "g/qwen", "qwen3.8-27b")],
  gemini: [
    opt("simples", "g/lite", "flash-lite"), opt("dia", "g/flash", "flash"),
    opt("parrudo", "g/38", "flash 3.8", { ok: false, why: "rede ou tempo esgotado", permanent: false }),
    opt("inteligente", "g/pro", "pro", { ok: false, why: "sem cota grátis", permanent: true, selectable: false }),
  ],
  codex: [opt("simples", "gpt-6-luna", "GPT-6 Luna"), opt("dia", "gpt-6.1-sol", "GPT-6.1 Sol", { ok: null, checked_at: null })],
};

test("options: ordem simples → mais inteligente e backend sem tabela = lista vazia (FCC)", () => {
  assert.deepEqual(M.options(models, "claude_code").map((o) => o.tier), M.TIERS);
  assert.deepEqual(M.options(models, "fcc"), []);
  assert.deepEqual(M.options(null, "claude_code"), []);
});

test("resolve: nível existente, ausente (desce), cinza (desce), nada abaixo (null)", () => {
  assert.equal(M.resolve(models, "claude_code", "parrudo").option.model, "claude-opus-5-5");
  const groq = M.resolve(models, "groq", "inteligente"); // Groq não tem inteligente: desce para parrudo
  assert.deepEqual([groq.tier, groq.asked, groq.stepped], ["parrudo", "inteligente", true]);
  const nvidia = M.resolve(models, "nvidia", "parrudo"); // parrudo e dia cinza: cai em simples
  assert.deepEqual([nvidia.tier, nvidia.stepped], ["simples", true]);
  assert.equal(M.resolve(models, "gemini", "inteligente").tier, "parrudo"); // cinza permanente desce; o passageiro vale
  assert.equal(M.resolve(models, "gemini", "parrudo").stepped, false);       // falha passageira ainda é usada
  assert.equal(M.resolve(models, "claude_code", null), null);
  assert.equal(M.resolve(models, "claude_code", "nao-existe"), null);
  assert.equal(M.resolve(models, "fcc", "dia"), null);
});

test("rowText e tierName: 'parrudo — Opus 5.5', 'dia a dia', 'mais inteligente'", () => {
  assert.equal(M.rowText(models.claude_code[2]), "parrudo — Opus 5.5");
  assert.equal(M.tierName("dia"), "dia a dia");
  assert.equal(M.tierName("inteligente"), "mais inteligente");
});

test("note: cinza mostra o motivo; falha passageira mostra motivo e data; sem medição diz 'não medido'; medido ok = vazio", () => {
  assert.equal(M.note(models.nvidia[1]), "404 modelo não encontrado para esta conta");
  assert.equal(M.note(models.gemini[2]), "falhou na medição de 12/11: rede ou tempo esgotado (pode passar)");
  assert.equal(M.note(models.codex[1]), "não medido");
  assert.equal(M.note(models.claude_code[0]), "");
  assert.equal(M.shortDate("lixo"), "");
});

test("comparison: 4 níveis com o 'para quê' e o $ nos pagos", () => {
  const rows = M.comparison(models, "claude_code", true);
  assert.deepEqual(rows.map((r) => r.purpose), ["pergunta rápida", "trabalho normal", "tarefa grande", "o difícil"]);
  assert.deepEqual(rows.map((r) => r.name), ["simples", "dia a dia", "parrudo", "mais inteligente"]);
  assert.ok(rows.every((r) => r.paid === true));
  assert.ok(M.comparison(models, "groq", false).every((r) => r.paid === false));
  const grey = M.comparison(models, "nvidia", false).filter((r) => !r.selectable);
  assert.deepEqual(grey.map((r) => r.tier), ["dia", "parrudo"]);
  assert.ok(grey.every((r) => r.note.length > 0));
});

test("modelLabel: rótulo da tabela, ou o id cru quando não bate", () => {
  assert.equal(M.modelLabel(models, "claude_code", "claude-opus-5-5"), "Opus 5.5");
  assert.equal(M.modelLabel(models, "claude_code", "outro-modelo"), "outro-modelo");
  assert.equal(M.modelLabel(models, "claude_code", null), "");
});

test("index.html carrega models.js antes do app.js; app.js escreve por textContent (sem innerHTML com dados)", () => {
  const web = path.join(__dirname, "..", "..", "web");
  const html = fs.readFileSync(path.join(web, "index.html"), "utf8");
  assert.ok(html.indexOf("models.js") > 0 && html.indexOf("models.js") < html.indexOf("app.js"));
  const src = fs.readFileSync(path.join(web, "models.js"), "utf8");
  assert.ok(!/innerHTML|insertAdjacentHTML|document\.write/.test(src));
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
