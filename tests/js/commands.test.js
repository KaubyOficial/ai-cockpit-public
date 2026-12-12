// Unit do filtro e da decisão do "/" (web/commands.js). `node tests/js/commands.test.js`.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const C = require(path.join(__dirname, "..", "..", "web", "commands.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);
const item = (name, source, extra) => Object.assign({ name, description: "", source, works: true, why: "" }, extra);
const LIST = [
  item("mcp", "claude", { description: "Manage MCP server connections" }),
  item("status", "claude", { works: false, why: "só no terminal", description: "Show status" }),
  item("reload-skills", "claude", { description: "Re-scan skill directories" }),
  item("code-review", "skill", { description: "Review the current diff" }),
  item("humanizer", "skill", { description: "Remove signs of AI writing", scope: "global" }),
  item("usage", "cockpit", { description: "Cota e saldo" }),
  item("clear", "cockpit", { description: "Conversa nova" }),
];
const names = (l) => l.map((i) => i.name);

test("sem texto lista tudo, nas seções Claude Code, Skills, Cockpit", () => {
  const out = C.filter(LIST, "");
  assert.equal(out.length, LIST.length);
  assert.deepEqual(out.map((i) => i.source), ["claude", "claude", "claude", "skill", "skill", "cockpit", "cockpit"]);
});

test("filtra a cada letra: começo do nome, depois meio do nome, depois descrição", () => {
  const list = [
    item("zeta-review", "skill", { description: "x" }),
    item("review", "skill", { description: "x" }),
    item("alpha", "skill", { description: "faz um review do código" }),
    item("preview-it", "skill", { description: "x" }),
  ];
  assert.deepEqual(names(C.filter(list, "rev")), ["review", "zeta-review", "preview-it", "alpha"]);
  assert.deepEqual(names(C.filter(list, "revi")), ["review", "zeta-review", "preview-it", "alpha"]);
  assert.deepEqual(names(C.filter(list, "reviewx")), []);
});

test("a ordem das seções vale mesmo quando o casamento é melhor em outra seção", () => {
  const list = [item("mcp-x", "cockpit"), item("amcp", "claude"), item("mcp", "skill")];
  assert.deepEqual(list.length, 3);
  assert.deepEqual(C.filter(list, "mcp").map((i) => i.source), ["claude", "skill", "cockpit"]);
});

test("não diferencia maiúsculas e não tem limite de itens", () => {
  const big = [];
  for (let i = 0; i < 1000; i += 1) big.push(item("cmd" + i, "skill"));
  assert.equal(C.filter(big, "CMD").length, 1000);
  assert.deepEqual(names(C.filter(LIST, "MCP")), ["mcp"]);
});

test("parse: só /nome seguido de espaço ou do fim é comando", () => {
  assert.deepEqual(C.parse("/usage"), { name: "usage", args: "" });
  assert.deepEqual(C.parse("  /code-review  src/app.py "), { name: "code-review", args: "src/app.py" });
  assert.deepEqual(C.parse("/plugin:skill a b"), { name: "plugin:skill", args: "a b" });
  for (const text of ["", "oi /usage", "/etc/passwd", "/", "//x", "/ x", "C:/x", "/.hidden"]) assert.equal(C.parse(text), null, text);
});

test("decide: texto normal e comando que passa vão ao chat", () => {
  assert.deepEqual(C.decide(LIST, "oi, tudo bem?"), { kind: "send" });
  assert.deepEqual(C.decide(LIST, "/mcp"), { kind: "send" });
  assert.deepEqual(C.decide(LIST, "/humanizer um texto"), { kind: "send" });
  assert.deepEqual(C.decide(LIST, "/etc/passwd é um arquivo"), { kind: "send" });
});

test("decide: comando do cockpit roda local, com os argumentos", () => {
  assert.deepEqual(C.decide(LIST, "/usage"), { kind: "local", name: "usage", args: "" });
  assert.deepEqual(C.decide(LIST, "/clear tudo"), { kind: "local", name: "clear", args: "tudo" });
});

test("decide: cinza e desconhecido NÃO enviam nada", () => {
  const gray = C.decide(LIST, "/status");
  assert.equal(gray.kind, "blocked");
  assert.match(gray.message, /só no terminal/);
  assert.equal(C.decide(LIST, "/nao-existe").kind, "blocked");
  const other = [item("mcp", "claude", { works: false, why: "só no Claude Code" })];
  assert.match(C.decide(other, "/mcp").message, /só no Claude Code/);
});

test("decide: sem lista carregada nunca bloqueia", () => {
  assert.deepEqual(C.decide(null, "/status"), { kind: "send" });
  assert.deepEqual(C.decide([], "/qualquer"), { kind: "send" });
});

test("nome repetido: a skill do dono que funciona vence o embutido; o do cockpit vence tudo", () => {
  const list = [item("mcp", "claude", { works: false, why: "só no terminal" }), item("mcp", "skill")];
  assert.equal(C.pick(list, "mcp").source, "skill");
  assert.deepEqual(C.decide(list, "/mcp"), { kind: "send" });
  assert.equal(C.pick([item("usage", "claude"), item("usage", "cockpit")], "usage").source, "cockpit");
  assert.equal(C.pick(LIST, "zzz"), null);
});

test("rótulos das seções", () => {
  assert.deepEqual(C.SECTIONS.map((s) => s.label), ["Claude Code", "Skills", "Cockpit"]);
  assert.equal(C.sectionLabel("skill"), "Skills");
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
