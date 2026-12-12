/* Estado das abas de arquivo do leitor (Story 9.2): funções puras, sem DOM.
   Carregado antes do app.js (window.CockpitTabs) e testado no node (tests/js/tabs.test.js).
   Um "grupo" = { tabs: [chave...], active: chave | null }. O leitor tem 1 grupo hoje;
   a Story 9.3 acrescenta um 2º grupo ao lado sem mudar estas funções. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitTabs = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const STORE_MAX_ROOTS = 40; // pastas lembradas no navegador (as mais antigas saem)
  const VIEWS = ["code", "preview"];

  function createGroup() {
    return { tabs: [], active: null };
  }

  // Abre a aba no fim e ativa. Já aberta: só ativa. Devolve true se criou.
  function open(group, key) {
    const had = group.tabs.includes(key);
    if (!had) group.tabs.push(key);
    group.active = key;
    return !had;
  }

  function activate(group, key) {
    if (!group.tabs.includes(key)) return false;
    group.active = key;
    return true;
  }

  // Fecha a aba. Se era a ativa, passa para a vizinha da direita (ou da esquerda se era a última).
  // Devolve a chave ativa depois (ou null).
  function close(group, key) {
    const at = group.tabs.indexOf(key);
    if (at < 0) return group.active;
    group.tabs.splice(at, 1);
    if (group.active === key) group.active = group.tabs[Math.min(at, group.tabs.length - 1)] || null;
    return group.active;
  }

  // Põe a aba antes da posição `to` (índice na lista de ANTES de tirar a aba; to >= tamanho = fim).
  function move(group, key, to) {
    const from = group.tabs.indexOf(key);
    if (from < 0) return false;
    let at = Math.max(0, Math.min(to, group.tabs.length));
    group.tabs.splice(from, 1);
    if (from < at) at -= 1;
    group.tabs.splice(at, 0, key);
    return at !== from;
  }

  // Ctrl+Tab (step = 1) e Ctrl+Shift+Tab (step = -1): dá a volta nas pontas.
  function cycle(group, step) {
    const n = group.tabs.length;
    if (n === 0) return null;
    const at = group.tabs.indexOf(group.active);
    const next = at < 0 ? 0 : (at + (step < 0 ? -1 : 1) + n) % n;
    group.active = group.tabs[next];
    return group.active;
  }

  // Rótulo de cada aba: o nome; se dois nomes iguais estão abertos, acrescenta a pasta de cima.
  // items: [{ key, path }] (path relativo com "/"). Devolve { chave: rótulo }.
  function labels(items) {
    const count = new Map();
    const base = (p) => String(p).split("/").pop();
    for (const it of items) count.set(base(it.path), (count.get(base(it.path)) || 0) + 1);
    const out = {};
    for (const it of items) {
      const parts = String(it.path).split("/");
      const name = parts[parts.length - 1];
      out[it.key] = count.get(name) > 1 && parts.length > 1 ? name + " — " + parts[parts.length - 2] : name;
    }
    return out;
  }

  // ---- guardado no navegador, por pasta: { v: 1, roots: { chaveDaPasta: { root, tabs: [{path, view}], active } } }

  function emptyStore() {
    return { v: 1, roots: {} };
  }

  // Lê o que veio do navegador (texto JSON ou nada) sem confiar nele: devolve sempre um store válido.
  function parseStore(raw) {
    const store = emptyStore();
    let data = null;
    try {
      data = typeof raw === "string" ? JSON.parse(raw) : raw;
    } catch (err) {
      return store;
    }
    if (!data || data.v !== 1 || typeof data.roots !== "object" || data.roots === null) return store;
    for (const rk of Object.keys(data.roots)) {
      const e = data.roots[rk];
      if (!e || typeof e.root !== "string" || !e.root || !Array.isArray(e.tabs)) continue;
      const seen = new Set();
      const tabs = [];
      for (const t of e.tabs) {
        if (!t || typeof t.path !== "string" || !t.path || seen.has(t.path)) continue;
        seen.add(t.path);
        tabs.push({ path: t.path, view: VIEWS.includes(t.view) ? t.view : "code" });
      }
      if (!tabs.length) continue;
      store.roots[rk] = { root: e.root, tabs, active: seen.has(e.active) ? e.active : tabs[0].path };
    }
    return store;
  }

  // Entrada de uma pasta: files = [{ path, view, key }] na ordem das abas; activeKey = aba ativa do grupo.
  function makeEntry(root, files, activeKey, prevActivePath) {
    const tabs = files.map((f) => ({ path: f.path, view: VIEWS.includes(f.view) ? f.view : "code" }));
    if (!tabs.length) return null;
    const hit = files.find((f) => f.key === activeKey);
    let active = hit ? hit.path : prevActivePath;
    if (!tabs.some((t) => t.path === active)) active = tabs[0].path;
    return { root, tabs, active };
  }

  // Grava (ou apaga, se entry for nulo/vazio) a pasta no store; a mais recente vai para o fim; passou do teto, sai a mais antiga.
  function setEntry(store, rootKey, entry, maxRoots) {
    delete store.roots[rootKey];
    if (entry && entry.tabs && entry.tabs.length) store.roots[rootKey] = entry;
    const keys = Object.keys(store.roots);
    const cap = maxRoots || STORE_MAX_ROOTS;
    for (let i = 0; i < keys.length - cap; i += 1) delete store.roots[keys[i]];
    return store;
  }

  // ---- menu do botão direito na aba (Story 10.5). Só decide QUAIS itens aparecem e quais ficam cinza;
  // o app.js liga cada `id` à ação (a mesma do menu da árvore).
  // info = { special, md, sameRoot, index, tabs: [{ dirty }], compare: { rel, name } | null, rel }
  //   special: aba que não é arquivo (diff, lista); sameRoot: o arquivo é da pasta aberta na árvore;
  //   compare: o arquivo marcado em "Selecionar para comparar" (ou null).
  // Item: { id, label, disabled, confirm } ou { sep: true }. `confirm`: fechar vai perguntar (há aba com alteração não salva).
  function menuModel(info) {
    const tabs = info.tabs || [];
    const at = Math.max(0, Math.min(info.index | 0, tabs.length - 1));
    const dirtyAt = (list) => list.some((t) => t && t.dirty);
    const others = tabs.filter((_, i) => i !== at);
    const right = tabs.slice(at + 1);
    const saved = tabs.filter((t) => t && !t.dirty);
    const sep = { sep: true };
    const items = [
      { id: "close", label: "Fechar", disabled: false, confirm: !!(tabs[at] && tabs[at].dirty) },
      { id: "closeOthers", label: "Fechar outras", disabled: others.length === 0, confirm: dirtyAt(others) },
      { id: "closeRight", label: "Fechar à direita", disabled: right.length === 0, confirm: dirtyAt(right) },
      { id: "closeSaved", label: "Fechar salvas", disabled: saved.length === 0, confirm: false },
      { id: "closeAll", label: "Fechar todas", disabled: false, confirm: dirtyAt(tabs) },
    ];
    if (info.special) return items;
    const same = !!info.sameRoot;
    items.push(sep,
      { id: "copyPath", label: "Copiar caminho", disabled: false },
      { id: "copyRel", label: "Copiar caminho relativo", disabled: false }, sep,
      { id: "reveal", label: "Revelar no Explorador", disabled: false },
      { id: "showInTree", label: "Mostrar na árvore", disabled: !same }, sep,
      { id: "side", label: "Abrir ao lado", disabled: false });
    if (info.md) items.push({ id: "preview", label: "Abrir preview", disabled: false });
    items.push(
      { id: "browser", label: "Abrir no navegador", disabled: false },
      { id: "cursor", label: "Abrir no Cursor", disabled: false }, sep,
      { id: "rename", label: "Renomear…", disabled: !same }, sep,
      { id: "compareSelect", label: "Selecionar para comparar", disabled: !same });
    if (info.compare && info.compare.rel !== info.rel) {
      items.push({ id: "compareWith", label: "Comparar com o selecionado (" + info.compare.name + ")", disabled: !same });
    }
    items.push(sep,
      { id: "addChat", label: "Adicionar ao chat", disabled: !same },
      { id: "addNewChat", label: "Adicionar a um novo chat", disabled: !same }, sep,
      { id: "timeline", label: "Abrir linha do tempo", disabled: !same });
    return items;
  }

  return { createGroup, open, activate, close, move, cycle, labels, menuModel, emptyStore, parseStore, makeEntry, setEntry, STORE_MAX_ROOTS };
});
