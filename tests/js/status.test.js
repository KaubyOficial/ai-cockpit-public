// Unit dos textos do aviso de "rodando" (web/status.js). `node tests/js/status.test.js`.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const S = require(path.join(__dirname, "..", "..", "web", "status.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("tempo: segundos, minutos e total discreto", () => {
  assert.equal(S.fmtSecs(0), "0 s");
  assert.equal(S.fmtSecs(3.9), "3 s");
  assert.equal(S.fmtSecs(59.99), "59 s");
  assert.equal(S.fmtSecs(65), "1 min 05 s");
  assert.equal(S.fmtSecs(-4), "0 s");
  assert.equal(S.fmtElapsed(42000), "42 s");
  assert.equal(S.fmtElapsed(500), "<1 s");
  assert.equal(S.fmtElapsed(125000), "2 min 05 s");
  assert.equal(S.fmtElapsed(undefined), "");
  assert.equal(S.fmtElapsed(null), "");
});

test("pensando e aguardando contam o tempo desde o início da fase", () => {
  assert.equal(S.statusLine({ phase: "pensando", detail: "claude_code", since: 100 }, 103.2), "pensando… 3 s");
  assert.equal(S.statusLine({ phase: "aguardando", detail: "gemini", since: 100 }, 112), "aguardando resposta do gemini… 12 s");
  assert.equal(S.statusLine({ phase: "enviando", since: 100 }, 100), "enviando… 0 s");
});

test("troca de modelo: o aviso troca junto", () => {
  const st = { phase: "aguardando", detail: "groq", from: "gemini", since: 50 };
  assert.equal(S.statusLine(st, 52), "trocou para groq — aguardando… 2 s");
});

test("ferramenta mostra o passo já pronto do servidor, com o tempo do passo", () => {
  assert.equal(S.statusLine({ phase: "ferramenta", detail: "editando app.js", since: 10 }, 14), "editando app.js… 4 s");
  assert.equal(S.statusLine({ phase: "ferramenta", detail: "executando: npm test", since: 10 }, 10), "executando: npm test… 0 s");
  assert.equal(S.statusLine({ phase: "ferramenta", detail: "", since: 10 }, 11), "usando uma ferramenta… 1 s");
});

test("aprovação: aguardando você, com o tempo", () => {
  assert.equal(S.statusLine({ phase: "aprovacao", detail: "gemini quer criar a.txt", since: 10 }, 22), "aguardando você… 12 s");
});

test("escrevendo não mostra aviso; parado não conta tempo", () => {
  assert.equal(S.statusLine({ phase: "escrevendo", detail: "groq", since: 1 }, 9), null);
  assert.equal(S.statusParts({ phase: "escrevendo" }), null);
  assert.equal(S.statusLine({ phase: "parado", detail: "groq", since: 1 }, 99), "parado");
});

test("fase desconhecida (ex.: a 9.7 'aguardando você') mostra o detail com o tempo", () => {
  assert.equal(S.statusLine({ phase: "outra-fase", detail: "fazendo algo", since: 5 }, 8), "fazendo algo… 3 s");
  assert.equal(S.statusLine({ phase: "outra", detail: "", since: 5 }, 6), "outra… 1 s");
  assert.equal(S.statusLine({ phase: "", detail: "", since: 5 }, 6), "trabalhando… 1 s");
});

test("sem since válido o tempo começa agora", () => {
  assert.equal(S.statusLine({ phase: "pensando", detail: "x" }, 500), "pensando… 0 s");
  assert.equal(S.statusLine({ phase: "pensando", detail: "x", since: "lixo" }, 500), "pensando… 0 s");
});

test("servidor: resposta em andamento depois de recarregar a página", () => {
  assert.match(S.statusLine({ phase: "servidor", detail: "gemini", since: 1 }, 8), /^em andamento no servidor .*… 7 s$/);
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
