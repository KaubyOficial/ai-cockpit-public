/* Níveis de modelo por chat (Story 10.2): funções puras, sem DOM e sem rede.
   Carregado antes do app.js (window.CockpitModels) e testado no node (tests/js/models.test.js).
   Os dados vêm de GET /api/models: { backend: [{ tier, model, effort, label, ok, why, permanent, checked_at, selectable }] }
   (a mesma tabela e a mesma regra de cockpit/models.py: o servidor decide de verdade, esta cópia só mostra). */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitModels = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const TIERS = ["simples", "dia", "parrudo", "inteligente"];
  const TIER_NAME = { simples: "simples", dia: "dia a dia", parrudo: "parrudo", inteligente: "mais inteligente" };
  const TIER_PURPOSE = {
    simples: "pergunta rápida",
    dia: "trabalho normal",
    parrudo: "tarefa grande",
    inteligente: "o difícil",
  };

  function tierName(tier) {
    return TIER_NAME[tier] || String(tier || "");
  }

  function options(models, backendId) {
    const list = models && Array.isArray(models[backendId]) ? models[backendId] : [];
    return TIERS.map((t) => list.find((o) => o && o.tier === t)).filter(Boolean);
  }

  // Mesma regra do servidor (decisão 5.2): o nível pedido, ou o mais próximo ABAIXO que exista e não esteja cinza.
  // Devolve { tier, option, asked, stepped } ou null (sem nível, backend sem tabela, nada utilizável = padrão do ⚙).
  function resolve(models, backendId, tier) {
    if (!TIERS.includes(tier)) return null;
    const list = options(models, backendId);
    for (let i = TIERS.indexOf(tier); i >= 0; i--) {
      const option = list.find((o) => o.tier === TIERS[i]);
      if (option && option.selectable !== false) return { tier: TIERS[i], option, asked: tier, stepped: TIERS[i] !== tier };
    }
    return null;
  }

  // "12/11" de um carimbo ISO; "" se não entender (nunca inventa data).
  function shortDate(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
    return m ? m[3] + "/" + m[2] : "";
  }

  // Nota de cada linha do seletor:
  //  cinza (falha permanente) -> o motivo; falha passageira -> motivo + data da medição; sem medição -> "não medido".
  function note(option) {
    if (!option) return "";
    if (option.selectable === false) return option.why || "falhou na medição";
    if (option.ok === false) {
      const when = shortDate(option.checked_at);
      return "falhou na medição" + (when ? " de " + when : "") + ": " + (option.why || "sem detalhe") + " (pode passar)";
    }
    if (option.ok === null || option.ok === undefined) return "não medido";
    return "";
  }

  // "parrudo — Opus 5.5" (com o esforço quando o nível o fixa)
  function rowText(option) {
    return tierName(option.tier) + " — " + (option.label || option.model);
  }

  // Nome curto do modelo que respondeu: o rótulo da tabela quando o id bate, senão o id cru.
  function modelLabel(models, backendId, model) {
    if (!model) return "";
    const hit = options(models, backendId).find((o) => o.model === model);
    return hit ? hit.label : String(model);
  }

  // Linhas da comparação (a tabela 4.1 do backend atual): os 4 níveis lado a lado com o "para quê".
  function comparison(models, backendId, paid) {
    return options(models, backendId).map((o) => ({
      tier: o.tier, name: tierName(o.tier), purpose: TIER_PURPOSE[o.tier], model: o.model, label: o.label,
      paid: !!paid, selectable: o.selectable !== false, note: note(o),
    }));
  }

  return { TIERS, TIER_NAME, TIER_PURPOSE, tierName, options, resolve, shortDate, note, rowText, modelLabel, comparison };
});
