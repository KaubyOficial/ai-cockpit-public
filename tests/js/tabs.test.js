// Unit do estado das abas (web/tabs.js). Roda com `node tests/js/tabs.test.js`; sai com código != 0 se falhar.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const T = require(path.join(__dirname, "..", "..", "web", "tabs.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

function group(keys, active) {
  const g = T.createGroup();
  for (const k of keys) T.open(g, k);
  g.active = active === undefined ? (keys[keys.length - 1] || null) : active;
  return g;
}

test("abrir cria no fim e ativa; abrir de novo só foca (sem duplicar)", () => {
  const g = T.createGroup();
  assert.equal(T.open(g, "a"), true);
  assert.equal(T.open(g, "b"), true);
  assert.equal(T.open(g, "a"), false);
  assert.deepEqual(g.tabs, ["a", "b"]);
  assert.equal(g.active, "a");
});

test("sem limite de abas: 500 abas abertas", () => {
  const g = T.createGroup();
  for (let i = 0; i < 500; i += 1) T.open(g, "f" + i);
  assert.equal(g.tabs.length, 500);
  assert.equal(g.active, "f499");
});

test("fechar a ativa passa para a da direita; a última passa para a da esquerda; a única zera", () => {
  const g = group(["a", "b", "c"], "b");
  assert.equal(T.close(g, "b"), "c");
  assert.deepEqual(g.tabs, ["a", "c"]);
  assert.equal(T.close(g, "c"), "a");
  assert.equal(T.close(g, "a"), null);
  assert.deepEqual(g.tabs, []);
});

test("fechar uma aba que não é a ativa não muda a ativa; fechar chave inexistente é inofensivo", () => {
  const g = group(["a", "b", "c"], "c");
  assert.equal(T.close(g, "a"), "c");
  assert.equal(T.close(g, "zzz"), "c");
  assert.deepEqual(g.tabs, ["b", "c"]);
});

test("mover: antes de outra aba, para o fim, para o começo, no mesmo lugar", () => {
  const g = group(["a", "b", "c", "d"]);
  assert.equal(T.move(g, "a", 3), true);
  assert.deepEqual(g.tabs, ["b", "c", "a", "d"]);
  assert.equal(T.move(g, "d", 0), true);
  assert.deepEqual(g.tabs, ["d", "b", "c", "a"]);
  assert.equal(T.move(g, "d", 99), true);
  assert.deepEqual(g.tabs, ["b", "c", "a", "d"]);
  assert.equal(T.move(g, "c", 1), false);
  assert.equal(T.move(g, "x", 0), false);
  assert.deepEqual(g.tabs.slice().sort(), ["a", "b", "c", "d"]);
});

test("mover não muda a aba ativa", () => {
  const g = group(["a", "b", "c"], "b");
  T.move(g, "c", 0);
  assert.equal(g.active, "b");
});

test("Ctrl+Tab dá a volta nos dois sentidos; grupo vazio devolve null", () => {
  const g = group(["a", "b", "c"], "c");
  assert.equal(T.cycle(g, 1), "a");
  assert.equal(T.cycle(g, -1), "c");
  assert.equal(T.cycle(g, -1), "b");
  assert.equal(T.cycle(T.createGroup(), 1), null);
  const solo = group(["a"]);
  assert.equal(T.cycle(solo, 1), "a");
});

test("ativar só aceita aba aberta", () => {
  const g = group(["a", "b"], "a");
  assert.equal(T.activate(g, "b"), true);
  assert.equal(T.activate(g, "z"), false);
  assert.equal(g.active, "b");
});

test("rótulos: nome simples; nomes iguais ganham a pasta de cima", () => {
  const out = T.labels([
    { key: "1", path: "a/index.html" }, { key: "2", path: "b/index.html" }, { key: "3", path: "readme.md" },
  ]);
  assert.equal(out["1"], "index.html — a");
  assert.equal(out["2"], "index.html — b");
  assert.equal(out["3"], "readme.md");
});

test("store: texto estragado ou de outra versão vira store vazio", () => {
  for (const raw of [null, "", "{", "[]", '{"v":2,"roots":{}}', '{"v":1}', '{"v":1,"roots":null}']) {
    assert.deepEqual(T.parseStore(raw), T.emptyStore(), String(raw));
  }
});

test("store: limpa entradas inválidas, duplicadas e modo desconhecido", () => {
  const raw = JSON.stringify({ v: 1, roots: {
    "c:/p": { root: "C:\p", tabs: [{ path: "a.md", view: "preview" }, { path: "a.md", view: "code" }, { path: "b.py", view: "xx" }, { path: "" }, null], active: "nao-existe" },
    "c:/vazio": { root: "C:\vazio", tabs: [] },
    "c:/ruim": { tabs: [{ path: "x" }] },
  } });
  const s = T.parseStore(raw);
  assert.deepEqual(Object.keys(s.roots), ["c:/p"]);
  assert.deepEqual(s.roots["c:/p"].tabs, [{ path: "a.md", view: "preview" }, { path: "b.py", view: "code" }]);
  assert.equal(s.roots["c:/p"].active, "a.md");
});

test("entrada da pasta: ordem das abas, modo e ativa; sem abas = nulo", () => {
  const files = [{ key: "k1", path: "a.md", view: "preview" }, { key: "k2", path: "b.py", view: undefined }];
  assert.deepEqual(T.makeEntry("C:\p", files, "k2", null), { root: "C:\p", tabs: [{ path: "a.md", view: "preview" }, { path: "b.py", view: "code" }], active: "b.py" });
  assert.equal(T.makeEntry("C:\p", files, "outra-pasta", "b.py").active, "b.py"); // ativa é de outra pasta: mantém a anterior
  assert.equal(T.makeEntry("C:\p", files, "outra-pasta", "sumiu.py").active, "a.md");
  assert.equal(T.makeEntry("C:\p", [], null, null), null);
});

test("store: ida e volta, apagar pasta sem abas e teto de pastas lembradas", () => {
  let s = T.emptyStore();
  const e = (n) => ({ root: "R" + n, tabs: [{ path: "x", view: "code" }], active: "x" });
  for (let i = 0; i < 5; i += 1) T.setEntry(s, "r" + i, e(i), 3);
  assert.deepEqual(Object.keys(s.roots), ["r2", "r3", "r4"]);
  T.setEntry(s, "r2", e(2), 3); // mexeu de novo: vai para o fim
  assert.deepEqual(Object.keys(s.roots), ["r3", "r4", "r2"]);
  T.setEntry(s, "r3", null, 3);
  assert.deepEqual(Object.keys(s.roots), ["r4", "r2"]);
  s = T.parseStore(JSON.stringify(s));
  assert.deepEqual(Object.keys(s.roots), ["r4", "r2"]);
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
