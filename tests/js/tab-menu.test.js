// Menu do botão direito na aba (Story 10.5): que itens aparecem e quais ficam cinza. `node tests/js/tab-menu.test.js`.
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const T = require(path.join(__dirname, "..", "..", "web", "tabs.js"));

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

const ids = (model) => model.filter((i) => !i.sep).map((i) => i.id);
const item = (model, id) => model.find((i) => i.id === id);
const info = (over) => Object.assign({
  special: false, md: false, sameRoot: true, rel: "a/x.txt", index: 1,
  tabs: [{ dirty: false }, { dirty: false }, { dirty: false }], compare: null,
}, over);

test("arquivo comum: todos os itens do pedido, sem Abrir preview nem Comparar com o selecionado", () => {
  const m = T.menuModel(info());
  assert.deepEqual(ids(m), ["close", "closeOthers", "closeRight", "closeSaved", "closeAll", "copyPath", "copyRel",
    "reveal", "showInTree", "side", "browser", "cursor", "rename", "compareSelect", "addChat", "addNewChat", "timeline"]);
  assert.equal(item(m, "close").label, "Fechar");
  assert.equal(item(m, "timeline").label, "Abrir linha do tempo");
  assert.equal(item(m, "cursor").label, "Abrir no Cursor");
  assert.equal(m.filter((i) => i.disabled).length, 0);
});

test(".md: aparece Abrir preview, logo depois de Abrir ao lado", () => {
  const m = T.menuModel(info({ md: true, rel: "docs/a.md" }));
  const list = ids(m);
  assert.equal(list[list.indexOf("side") + 1], "preview");
  assert.equal(item(m, "preview").label, "Abrir preview");
  assert.equal(item(m, "preview").disabled, false);
});

test("com outro arquivo marcado para comparar: aparece Comparar com o selecionado (nome); o próprio, não", () => {
  const other = T.menuModel(info({ compare: { rel: "b/y.txt", name: "y.txt" } }));
  assert.equal(item(other, "compareWith").label, "Comparar com o selecionado (y.txt)");
  assert.ok(ids(other).includes("compareSelect"));
  const self = T.menuModel(info({ compare: { rel: "a/x.txt", name: "x.txt" } }));
  assert.equal(item(self, "compareWith"), undefined);
});

test("aba suja: Fechar e Fechar todas pedem confirmação; Fechar salvas deixa a suja e não pergunta", () => {
  const m = T.menuModel(info({ index: 0, tabs: [{ dirty: true }, { dirty: false }, { dirty: false }] }));
  assert.equal(item(m, "close").confirm, true);
  assert.equal(item(m, "closeAll").confirm, true);
  assert.equal(item(m, "closeOthers").confirm, false); // as outras estão salvas
  assert.equal(item(m, "closeRight").confirm, false);
  assert.equal(item(m, "closeSaved").confirm, false);
  assert.equal(item(m, "closeSaved").disabled, false);
});

test("Fechar outras e Fechar à direita perguntam quando a suja está entre as que fecham", () => {
  const m = T.menuModel(info({ index: 0, tabs: [{ dirty: false }, { dirty: true }, { dirty: false }] }));
  assert.equal(item(m, "close").confirm, false);
  assert.equal(item(m, "closeOthers").confirm, true);
  assert.equal(item(m, "closeRight").confirm, true);
});

test("última aba: Fechar à direita cinza; aba única: Fechar outras cinza; tudo sujo: Fechar salvas cinza", () => {
  const last = T.menuModel(info({ index: 2 }));
  assert.equal(item(last, "closeRight").disabled, true);
  assert.equal(item(last, "closeOthers").disabled, false);
  const alone = T.menuModel(info({ index: 0, tabs: [{ dirty: false }] }));
  assert.equal(item(alone, "closeOthers").disabled, true);
  assert.equal(item(alone, "closeRight").disabled, true);
  const allDirty = T.menuModel(info({ index: 0, tabs: [{ dirty: true }, { dirty: true }] }));
  assert.equal(item(allDirty, "closeSaved").disabled, true);
});

test("arquivo de outra pasta que a da árvore: ações da árvore ficam cinza, as de caminho, Explorador e Cursor seguem", () => {
  const m = T.menuModel(info({ sameRoot: false }));
  for (const id of ["showInTree", "rename", "compareSelect", "addChat", "addNewChat", "timeline"]) assert.equal(item(m, id).disabled, true, id);
  for (const id of ["copyPath", "copyRel", "reveal", "side", "browser", "cursor"]) assert.equal(item(m, id).disabled, false, id);
});

test("aba especial (diff, lista): só os itens de fechar", () => {
  const m = T.menuModel(info({ special: true }));
  assert.deepEqual(ids(m), ["close", "closeOthers", "closeRight", "closeSaved", "closeAll"]);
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
