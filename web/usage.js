/* Textos da cota do Claude Code (Story 10.6, parte da tela): funções puras, sem DOM.
   Carregado antes do app.js (window.CockpitUsage) e testado no node (tests/js/usage.test.js).
   Os campos vêm de GET /api/status (entrada `claude_code`): read_label, reading, error, raw, windows. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitUsage = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const FAST_POLL_MS = 2500;      // enquanto o /usage roda, olha de novo a cada 2,5 s
  const FAST_POLL_MAX_MS = 180000; // e desiste de olhar rápido depois de 3 min (volta ao ritmo normal)

  function capitalize(text) {
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
  }

  // Nome da janela como aparece na tela. "seven_day_fable" -> "semana · Fable"; no Claude Code, "7d" -> "semana".
  // "5h" (e qualquer outro nome) fica como veio.
  function windowLabel(name, id) {
    const text = String(name);
    const per = /^seven_day_(.+)$/.exec(text);
    if (per) return "semana · " + capitalize(per[1].split("_").filter(Boolean).join(" "));
    if (text === "seven_day") return "semana";
    if (text === "five_hour") return "5h";
    if (id === "claude_code" && text === "7d") return "semana";
    return text;
  }

  // Acrescenta o motivo da falha ao "desconhecido" (sem repetir se o servidor já o pôs no texto).
  function withError(used, entry) {
    if (!entry || entry.source !== "desconhecido" || typeof entry.error !== "string" || !entry.error) return used;
    return String(used).includes(entry.error) ? used : used + " · " + entry.error;
  }

  // Linhas pequenas sob o saldo do Claude: "lendo…", a fonte e hora da leitura, e falha de uma leitura nova
  // quando ainda há uma boa (medido) à vista.
  function subLines(entry) {
    if (!entry) return [];
    const out = [];
    if (entry.reading) out.push("lendo…");
    if (typeof entry.read_label === "string" && entry.read_label) out.push(entry.read_label);
    if (entry.source === "medido" && typeof entry.error === "string" && entry.error) out.push("falha ao atualizar: " + entry.error);
    return out;
  }

  // Texto cru do /usage (só quando o formato não foi entendido); nunca HTML.
  function rawText(entry) {
    return entry && typeof entry.raw === "string" ? entry.raw : "";
  }

  function anyReading(statusById) {
    return Object.values(statusById || {}).some((e) => e && e.reading === true);
  }

  return { windowLabel, withError, subLines, rawText, anyReading, FAST_POLL_MS, FAST_POLL_MAX_MS };
});
