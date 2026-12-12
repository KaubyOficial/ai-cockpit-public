// Textos da cota do Claude Code (web/usage.js, Story 10.6). `node tests/js/usage.test.js`.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const U = require(path.join(__dirname, "..", "..", "web", "usage.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("nome das janelas: 5h fica, semana por modelo vira semana · Modelo, 7d do Claude vira semana", () => {
  assert.equal(U.windowLabel("5h", "claude_code"), "5h");
  assert.equal(U.windowLabel("five_hour", "claude_code"), "5h");
  assert.equal(U.windowLabel("7d", "claude_code"), "semana");
  assert.equal(U.windowLabel("seven_day", "claude_code"), "semana");
  assert.equal(U.windowLabel("seven_day_fable", "claude_code"), "semana · Fable");
  assert.equal(U.windowLabel("seven_day_big_model", "claude_code"), "semana · Big model");
  assert.equal(U.windowLabel("7d", "codex"), "7d"); // outras IAs não mudam
  assert.equal(U.windowLabel("5h", "codex"), "5h");
});

test("subLines: lendo… primeiro, depois a fonte e a hora da leitura", () => {
  assert.deepEqual(U.subLines({ reading: true, read_label: "lido do /usage 00:12", source: "medido" }), ["lendo…", "lido do /usage 00:12"]);
  assert.deepEqual(U.subLines({ reading: false, read_label: "lido do /usage 00:12", source: "medido" }), ["lido do /usage 00:12"]);
  assert.deepEqual(U.subLines({ reading: true, source: "desconhecido" }), ["lendo…"]);
  assert.deepEqual(U.subLines({ source: "desconhecido" }), []);
  assert.deepEqual(U.subLines(undefined), []);
});

test("leitura boa antiga + falha de uma nova: mostra a falha sem esconder a leitura", () => {
  const lines = U.subLines({ source: "medido", read_label: "lido do stream 10:00", error: "claude demorou demais" });
  assert.deepEqual(lines, ["lido do stream 10:00", "falha ao atualizar: claude demorou demais"]);
});

test("falha = desconhecido + o motivo, sem repetir o que o servidor já pôs no texto", () => {
  assert.equal(U.withError("desconhecido", { source: "desconhecido", error: "sem login" }), "desconhecido · sem login");
  assert.equal(U.withError("desconhecido (sem login)", { source: "desconhecido", error: "sem login" }), "desconhecido (sem login)");
  assert.equal(U.withError("semana 41%", { source: "medido", error: "sem login" }), "semana 41%");
  assert.equal(U.withError("desconhecido", { source: "desconhecido" }), "desconhecido");
});

test("texto cru só quando é texto", () => {
  assert.equal(U.rawText({ raw: "<b>x</b>\nlinha" }), "<b>x</b>\nlinha");
  assert.equal(U.rawText({}), "");
  assert.equal(U.rawText({ raw: 5 }), "");
  assert.equal(U.rawText(null), "");
});

test("anyReading e os tempos do poll rápido", () => {
  assert.equal(U.anyReading({ a: { reading: false }, b: { reading: true } }), true);
  assert.equal(U.anyReading({ a: {}, b: null }), false);
  assert.equal(U.anyReading(undefined), false);
  assert.ok(U.FAST_POLL_MS >= 2000 && U.FAST_POLL_MS <= 3000);
  assert.ok(U.FAST_POLL_MAX_MS > U.FAST_POLL_MS);
});

let failed = 0;
for (const [name, fn] of tests) {
  try {
    fn();
    console.log("ok   " + name);
  } catch (err) {
    failed += 1;
    console.log("FAIL " + name + "\n     " + String(err && err.message).split("\n").join("\n     "));
  }
}
console.log(tests.length - failed + "/" + tests.length + " passaram");
process.exit(failed ? 1 : 0);
