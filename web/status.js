/* Textos do aviso de "rodando" (Story 9.4): funções puras, sem DOM. Carregado antes do app.js (window.CockpitStatus)
   e testado no node (tests/js/status.test.js). O servidor manda {phase, detail, since[, from]}; `since` = epoch em segundos. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.CockpitStatus = api;
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  function fmtSecs(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    return s < 60 ? s + " s" : Math.floor(s / 60) + " min " + String(s % 60).padStart(2, "0") + " s";
  }

  // tempo total da resposta, discreto: "42 s", "1 min 05 s", "<1 s"
  function fmtElapsed(ms) {
    if (typeof ms !== "number" || !(ms >= 0)) return "";
    return ms < 1000 ? "<1 s" : fmtSecs(ms / 1000);
  }

  // { text, timer } por fase; null = nada a mostrar (o texto da resposta já é o sinal).
  // Fase desconhecida (a 9.7 acrescenta "aguardando você") mostra o detail com o tempo.
  function statusParts(st) {
    const who = st.detail || "";
    switch (st.phase) {
      case "enviando": return { text: "enviando…", timer: true };
      case "pensando": return { text: "pensando…", timer: true };
      case "aguardando":
        return { text: st.from ? "trocou para " + who + " — aguardando…" : "aguardando resposta do " + who + "…", timer: true };
      case "ferramenta": return { text: (who || "usando uma ferramenta") + "…", timer: true };
      case "aprovacao": return { text: "aguardando você…", timer: true }; // 9.7: o servidor espera o clique no cartão
      case "escrevendo": return null;
      case "parado": return { text: "parado", timer: false };
      case "servidor": return { text: "em andamento no servidor (a resposta aparece quando terminar)…", timer: true };
      default: return { text: (who || st.phase || "trabalhando") + "…", timer: true };
    }
  }

  // linha completa; `now` em segundos (epoch)
  function statusLine(st, now) {
    const parts = statusParts(st);
    if (!parts) return null;
    const since = Number(st.since) || now;
    return parts.text + (parts.timer ? " " + fmtSecs(now - since) : "");
  }

  return { fmtSecs, fmtElapsed, statusParts, statusLine };
});
