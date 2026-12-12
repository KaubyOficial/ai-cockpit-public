// Cache da lista do "/" (Story 10.0): memória + localStorage por chat+backend+pasta. O trecho entre
// COMMANDS-CACHE-BEGIN/END de web/app.js é carregado aqui com um localStorage simulado.
// `node tests/js/commands-cache.test.js`.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "..", "..", "web", "app.js"), "utf8");
const m = /\/\/ COMMANDS-CACHE-BEGIN\n([\s\S]*?)\/\/ COMMANDS-CACHE-END/.exec(src);
assert.ok(m, "marcadores COMMANDS-CACHE não encontrados em web/app.js");

function load(storage) {
  const lsGet = (key) => { if (storage.broken) throw new Error("bloqueado"); return storage.map.has(key) ? storage.map.get(key) : null; };
  const lsSet = (key, value) => { if (storage.broken) throw new Error("bloqueado"); storage.map.set(key, value); };
  // o app.js usa lsGet/lsSet com try/catch próprio; aqui reproduzimos o mesmo contrato (devolve null / ignora)
  const safeGet = (k) => { try { return lsGet(k); } catch (e) { return null; } };
  const safeSet = (k, v) => { try { lsSet(k, v); } catch (e) { /* ignora */ } };
  const ctx = { lsGet: safeGet, lsSet: safeSet, JSON, Date, Map, Object, Array, Math };
  vm.createContext(ctx);
  vm.runInContext(m[1] + "\nthis.api = { commandsKey, commandsCached, commandsRemember, commandsMem, MAX: COMMANDS_STORE_MAX };", ctx);
  return ctx.api;
}
const newStorage = () => ({ map: new Map(), broken: false });
const view = (id, dir, backend) => ({ id, chat: { backend: backend || "gemini", project_dir: dir || "" } });
const LIST = [{ name: "usage", source: "cockpit", works: true }, { name: "mcp", source: "claude", works: true }];

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("sem nada guardado: null (comportamento de antes, busca no servidor)", () => {
  assert.equal(load(newStorage()).commandsCached(view("a", "C:/p")), null);
});

test("guardou: devolve na hora, e sobrevive a recarregar a página (nova memória, mesmo localStorage)", () => {
  const st = newStorage();
  const a = load(st);
  assert.equal(a.commandsRemember(view("a", "C:/p"), LIST), true);
  assert.deepEqual(a.commandsCached(view("a", "C:/p")), LIST);
  const b = load(st); // página recarregada
  assert.equal(b.commandsMem.size, 0);
  assert.deepEqual(b.commandsCached(view("a", "C:/p")), LIST);
  assert.equal(b.commandsMem.size, 1);
});

test("a chave é chat+backend+pasta: outro chat, outra pasta ou outro backend não herdam", () => {
  const a = load(newStorage());
  a.commandsRemember(view("a", "C:/p", "gemini"), LIST);
  assert.equal(a.commandsCached(view("b", "C:/p", "gemini")), null);
  assert.equal(a.commandsCached(view("a", "C:/q", "gemini")), null);
  assert.equal(a.commandsCached(view("a", "C:/p", "groq")), null);
});

test("commandsRemember avisa se mudou: igual = false, diferente = true", () => {
  const a = load(newStorage());
  assert.equal(a.commandsRemember(view("a"), LIST), true);
  assert.equal(a.commandsRemember(view("a"), LIST.map((i) => ({ ...i }))), false);
  assert.equal(a.commandsRemember(view("a"), LIST.concat([{ name: "novo", source: "skill", works: true }])), true);
  assert.equal(a.commandsCached(view("a")).length, 3);
});

test("localStorage bloqueado: funciona só pela memória, sem exceção", () => {
  const st = newStorage();
  st.broken = true;
  const a = load(st);
  assert.equal(a.commandsCached(view("a")), null);
  assert.equal(a.commandsRemember(view("a"), LIST), true);
  assert.deepEqual(a.commandsCached(view("a")), LIST);
});

test("localStorage com lixo no lugar do JSON: ignora e segue", () => {
  const st = newStorage();
  st.map.set("cockpit.commands.v1", "{isso não é json");
  const a = load(st);
  assert.equal(a.commandsCached(view("a")), null);
  st.map.set("cockpit.commands.v1", "[1,2]");
  assert.equal(load(st).commandsCached(view("a")), null);
  assert.equal(a.commandsRemember(view("a"), LIST), true);
});

test("guarda só os MAX mais recentes no localStorage", () => {
  const st = newStorage();
  const a = load(st);
  for (let i = 0; i < a.MAX + 10; i += 1) a.commandsRemember(view("c" + i), LIST);
  const stored = JSON.parse(st.map.get("cockpit.commands.v1"));
  assert.equal(Object.keys(stored).length, a.MAX);
  assert.ok(!("c0|gemini|" in stored) && ("c" + (a.MAX + 9) + "|gemini|") in stored);
});

let failed = 0;
for (const [name, fn] of tests) {
  try { fn(); console.log("ok  " + name); } catch (err) { failed += 1; console.log("FALHOU " + name + "\n" + err.stack); }
}
console.log(`${tests.length - failed}/${tests.length}`);
process.exit(failed ? 1 : 0);
