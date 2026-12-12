/* Lista do "/" do campo de escrita (Story 9.5): funções puras, sem DOM e sem rede.
   Carregado antes do app.js (window.CockpitCommands) e testado no node (tests/js/commands.test.js).
   Os itens vêm de GET /api/commands: { name, description, source: "claude"|"skill"|"cockpit", works, why, scope? }. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitCommands = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  // ordem das seções na lista
  const SECTIONS = [
    { source: "claude", label: "Claude Code" },
    { source: "skill", label: "Skills" },
    { source: "cockpit", label: "Cockpit" },
  ];
  const ORDER = { claude: 0, skill: 1, cockpit: 2 };
  // mesmo formato do servidor (cockpit/skills.py): "/nome" seguido de espaço ou do fim; "/etc/passwd" não é comando
  const NAME_RE = /^\/([A-Za-z0-9][\w:.-]*)(?:\s+([\s\S]*))?$/;

  function sectionLabel(source) {
    const hit = SECTIONS.find((s) => s.source === source);
    return hit ? hit.label : source;
  }

  // Filtra a cada letra: começo do nome primeiro, depois meio do nome, depois a descrição.
  // Mantém as seções (Claude Code, Skills, Cockpit) e, dentro de cada uma, essa ordem. Sem limite de itens.
  function filter(list, query) {
    const q = String(query || "").toLowerCase();
    const out = [];
    list.forEach((item, index) => {
      const name = String(item.name).toLowerCase();
      let rank;
      if (!q || name.startsWith(q)) rank = 0;
      else if (name.includes(q)) rank = 1;
      else if (String(item.description || "").toLowerCase().includes(q)) rank = 2;
      else return;
      out.push({ item, rank, index });
    });
    out.sort((a, b) => (ORDER[a.item.source] - ORDER[b.item.source]) || (a.rank - b.rank) || (a.index - b.index));
    return out.map((x) => x.item);
  }

  function parse(text) {
    const m = NAME_RE.exec(String(text || "").trim());
    return m ? { name: m[1], args: (m[2] || "").trim() } : null;
  }

  // Entre itens de mesmo nome (skill com nome de comando embutido), o que funciona e é do dono vence.
  function pick(list, name) {
    const hits = list.filter((i) => i.name === name);
    if (!hits.length) return null;
    return hits.find((i) => i.source === "cockpit") || hits.find((i) => i.works && i.source === "skill") || hits.find((i) => i.works) || hits[0];
  }

  // O que fazer com o texto que ele mandou:
  //  { kind: "send" }                 vai ao chat como sempre (não começa com /, ou comando que passa)
  //  { kind: "local", name, args }    o cockpit faz sozinho (/usage, /clear, /model, /cost, /context, /compact)
  //  { kind: "blocked", message }     cinza ou desconhecido: NÃO envia nada (um nome desconhecido gastaria uma chamada do modelo)
  // `list` nulo (a lista não carregou) = "send": a falta da lista nunca impede de conversar.
  function decide(list, text) {
    const cmd = parse(text);
    if (!cmd || !Array.isArray(list) || !list.length) return { kind: "send" };
    const item = pick(list, cmd.name);
    if (!item) return { kind: "blocked", message: "/" + cmd.name + " não existe na lista de comandos. Digite / para ver os que existem." };
    if (item.source === "cockpit") return { kind: "local", name: cmd.name, args: cmd.args };
    if (!item.works) return { kind: "blocked", message: "/" + cmd.name + ": " + (item.why || "não disponível aqui") + ". Nada foi enviado." };
    return { kind: "send" };
  }

  return { SECTIONS, sectionLabel, filter, parse, pick, decide };
});
