"use strict";
/*
 * AI Cockpit - tela (Epico 05). HTML + JS puro, sem framework, sem build, sem CDN.
 *
 * Regras que o resto do arquivo segue:
 * - Texto de modelo e conteudo de arquivo e nao confiavel: so entra na pagina por textContent /
 *   createTextNode (helper `el`). Nunca HTML montado com dados.
 * - O Chrome abre no maximo 6 conexoes HTTP/1.1 por host e cada resposta em andamento segura 1.
 *   Por isso: no maximo MAX_STREAMS respostas ao mesmo tempo e TODA chamada que nao e stream
 *   passa por uma fila (uma por vez). Nenhuma conexao fica aberta parada.
 * - localStorage so guarda o layout e as pastas recentes, sempre em try/catch; sem ele a
 *   pagina funciona igual (a conversa fica no servidor).
 */
(function () {

// ------------------------------------------------------------------ constantes

const MAX_STREAMS = 5;
const STATUS_EVERY_MS = 60000;
const API_TIMEOUT_MS = 30000;
const LS_LAYOUT = "aicockpit.layout.v1";
const LS_RECENT = "aicockpit.recent-dirs.v1";
const LS_SEEN = "aicockpit.seen.v1"; // por chat: quando ele olhou pela última vez (para "terminou e ainda não olhei")
const LS_FILES_W = "aicockpit.files-width.v1";
const LS_FILE_TABS = "aicockpit.file-tabs.v1";
const FILES_W_MIN = 180;
const FILES_W_DEFAULT = 280;
const CENTER_W_MIN = 440; // largura mínima das duas colunas de chat/leitor juntas
const DIFF_MAX_CHARS = 400000; // acima disto o "comparar" não monta a tabela lado a lado
const DISK_CHECK_MS = 4000; // confere no disco a aba ativa (sem alteração local) a cada tanto
const HL_MAX_CHARS = 100000; // acima disto o código aparece sem cores (cada tecla repintaria o arquivo inteiro)
const HL_SYNC_CHARS = 30000; // até aqui repinta na hora; acima, 1 vez por quadro
const PREVIEW_MAX_CHARS = 500000;
const PICK_TIMEOUT_MS = 11 * 60 * 1000; // o servidor segura o pedido até 10 min com o diálogo aberto
const STOPPED_SHOW_MS = 2500; // quanto tempo o aviso "parado" fica depois de Parar
const COMMANDS_TTL_MS = 30000; // a tela reaproveita a lista de comandos por 30 s (por chat, backend e pasta)
const NEEDS_DIR_RE = /precisa de uma pasta de projeto/;
// Extensão -> linguagem do highlight.js (toml usa o alias do ini). Sem entrada = texto sem cor.
const LANG_BY_EXT = {
  md: "markdown", markdown: "markdown", py: "python", pyw: "python", js: "javascript", mjs: "javascript", cjs: "javascript",
  ts: "typescript", json: "json", yml: "yaml", yaml: "yaml", ps1: "powershell", psm1: "powershell", sh: "bash",
  bash: "bash", css: "css", html: "xml", htm: "xml", xml: "xml", svg: "xml", toml: "toml", ini: "ini", cfg: "ini",
  sql: "sql",
};
const RECENT_MAX = 10;
const TREE_CHUNK = 300;
const SAVED_LIST_MAX = 30;
const AREA_NUMBERS = [1, 2, 3];
const EDIT_TOOL_RE = /^(edit|write|multiedit|notebookedit|file_change)$/i;
const COMPOSER_MIN_ROWS = 2;
const COMPOSER_MAX_ROWS = 4;
const DRAG_TYPE = "application/x-cockpit-tab";

// ------------------------------------------------------------------ utilitarios

const DOM_PROPS = new Set(["value", "checked", "disabled", "hidden", "readOnly", "draggable", "spellcheck"]);

function el(tag, props, ...kids) {
  const node = document.createElement(tag);
  if (props) {
    for (const [key, val] of Object.entries(props)) {
      if (val === undefined || val === null || val === false) continue;
      if (key === "class") node.className = val;
      else if (key === "text") node.textContent = val;
      else if (key.startsWith("on") && typeof val === "function") node.addEventListener(key.slice(2), val);
      else if (DOM_PROPS.has(key)) node[key] = val;
      else node.setAttribute(key, val === true ? "" : String(val));
    }
  }
  for (const kid of kids) {
    if (kid === undefined || kid === null || kid === false) continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function pad2(n) {
  return String(n).padStart(2, "0");
}

function hhmm(epochSeconds) {
  const d = new Date(epochSeconds * 1000);
  return pad2(d.getHours()) + ":" + pad2(d.getMinutes());
}

function hhmmNow() {
  return hhmm(Date.now() / 1000);
}

function shortDate(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return pad2(d.getDate()) + "/" + pad2(d.getMonth() + 1) + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
}

function fmtSize(bytes) {
  if (typeof bytes !== "number") return "";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1).replace(".", ",") + " KB";
  return (bytes / (1024 * 1024)).toFixed(2).replace(".", ",") + " MB";
}

function lsGet(key) {
  try {
    return window.localStorage.getItem(key);
  } catch (err) {
    return null;
  }
}

function lsSet(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch (err) {
    /* sem localStorage a pagina segue; so nao lembra o layout */
  }
}

// Caminhos: comparacao sem diferenca de maiuscula e de / contra \ (Windows).
function normPath(p) {
  let s = String(p || "").replace(/\\/g, "/");
  const unc = s.startsWith("//");
  s = s.replace(/\/{2,}/g, "/");
  if (unc) s = "/" + s;
  const drive = /^[a-zA-Z]:/.test(s) ? s.slice(0, 2) : "";
  const rest = drive ? s.slice(2) : s;
  const abs = rest.startsWith("/");
  const out = [];
  for (const part of rest.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") out.pop();
    else out.push(part);
  }
  return (drive + (abs ? "/" : "") + out.join("/")).toLowerCase();
}

function isAbsolutePath(p) {
  return /^[a-zA-Z]:[\\/]/.test(p) || p.startsWith("/") || p.startsWith("\\\\");
}

function absKey(dir, file) {
  if (!file) return "";
  return normPath(isAbsolutePath(file) ? file : String(dir || "") + "/" + file);
}

function relativeTo(dir, file) {
  if (!dir || !file) return file;
  const base = normPath(dir);
  const full = absKey(dir, file);
  if (full.startsWith(base + "/")) {
    const plain = String(isAbsolutePath(file) ? file : String(dir) + "/" + file).replace(/\\/g, "/");
    return plain.slice(plain.length - (full.length - base.length - 1));
  }
  return file;
}

// ------------------------------------------------------------------ API (fila: uma chamada por vez)

class ApiError extends Error {
  constructor(status, message, data) {
    super(message);
    this.status = status;
    this.data = data || null;
  }
}

async function rawRequest(method, path, body, timeoutMs) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs || API_TIMEOUT_MS);
  const init = { method, signal: ctl.signal, cache: "no-store", headers: {} };
  if (method !== "GET") init.headers["Content-Type"] = "application/json";
  if (body !== undefined) init.body = JSON.stringify(body);
  let resp;
  try {
    resp = await fetch(path, init);
  } catch (err) {
    if (err && err.name === "AbortError") throw new ApiError(0, "tempo esgotado falando com o servidor", null);
    throw new ApiError(0, "servidor fora do ar ou sem resposta", null);
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  let text = "";
  try {
    text = await resp.text();
    data = text ? JSON.parse(text) : null;
  } catch (err) {
    data = null;
  }
  if (!resp.ok) {
    const message = data && typeof data.error === "string" ? data.error : "erro " + resp.status;
    throw new ApiError(resp.status, message, data);
  }
  return data;
}

let queueTail = Promise.resolve();

function api(method, path, body, timeoutMs) {
  const run = queueTail.then(() => rawRequest(method, path, body, timeoutMs));
  queueTail = run.catch(() => undefined);
  return run;
}

// ------------------------------------------------------------------ estado

const state = {
  config: null,
  maxOpen: 5,
  statusById: {},
  statusReadAt: null,
  statusFailed: false,
  memoryGlobal: null,
  areas: {
    1: { tabs: [], active: null },
    2: { tabs: [], active: null },
    3: { tabs: [], active: null },
  },
  views: new Map(),
  recentDirs: [],
  lastPicked: null,
  mcpBackends: [],
  mcpWarning: "",
  models: {}, // GET /api/models: os 4 níveis de cada backend com a medição da 10.1 (Story 10.2)
  skillCache: new Map(),
  focusedView: null,
};

const ui = { areas: {}, filesArea: null, readerArea: null, confirmDlg: null, grid: null, popup: null, picking: false, slashView: null, cfgView: null, cfgAway: null, quotaBtn: null, quotaPop: null, quotaAway: null, usageLive: null, memoryBox: null, countBox: null };

// ------------------------------------------------------------------ aviso

let noticeTimer = null;

function notice(text, kind, ms) {
  const box = document.getElementById("notice");
  document.getElementById("notice-text").textContent = text;
  box.className = kind === "error" ? "error" : "";
  box.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { box.hidden = true; }, ms || 9000);
}

// ------------------------------------------------------------------ persistencia do layout

function saveLayout() {
  const layout = { v: 1, areas: {}, files: { root: ed.root, follow: ed.follow } };
  for (const n of AREA_NUMBERS) {
    const a = state.areas[n];
    layout.areas[n] = { tabs: a.tabs.slice(), active: a.active };
  }
  lsSet(LS_LAYOUT, JSON.stringify(layout));
}

function loadLayout() {
  const raw = lsGet(LS_LAYOUT);
  if (!raw) return null;
  try {
    const data = JSON.parse(raw);
    if (!data || data.v !== 1 || typeof data.areas !== "object" || data.areas === null) return null;
    return data;
  } catch (err) {
    return null;
  }
}

function loadRecentDirs() {
  try {
    const list = JSON.parse(lsGet(LS_RECENT) || "[]");
    state.recentDirs = Array.isArray(list) ? list.filter((x) => typeof x === "string" && x).slice(0, RECENT_MAX) : [];
  } catch (err) {
    state.recentDirs = [];
  }
  renderRecentDirs();
}

function addRecentDir(dir) {
  const clean = String(dir || "").trim();
  if (!clean) return;
  const key = normPath(clean);
  state.recentDirs = [clean, ...state.recentDirs.filter((d) => normPath(d) !== key)].slice(0, RECENT_MAX);
  lsSet(LS_RECENT, JSON.stringify(state.recentDirs));
  renderRecentDirs();
}

function renderRecentDirs() {
  const list = document.getElementById("recent-dirs");
  clear(list);
  for (const dir of state.recentDirs) list.append(el("option", { value: dir }));
}

// ------------------------------------------------------------------ backends e saldo

function orderedBackendIds() {
  const cfg = state.config;
  if (!cfg) return [];
  const all = Object.keys(cfg.backends || {});
  const first = (cfg.order || []).filter((id) => all.includes(id));
  return [...first, ...all.filter((id) => !first.includes(id))];
}

function fmtNum(n) {
  return Number(n).toLocaleString("pt-BR");
}

function fmtPct(p) {
  return (Math.round(p * 10) / 10).toString().replace(".", ",") + "%";
}

// Mesmo texto da tabela de `python -m cockpit status` (quota.format_used): nunca numero nao medido.
function fmtUsed(entry) {
  if (!entry) return "...";
  if (entry.source === "desconhecido") {
    if ("windows" in entry && entry.read_at) return "desconhecido (última leitura " + hhmm(entry.read_at) + ")";
    return "desconhecido";
  }
  if (Array.isArray(entry.windows) && entry.windows.length) {
    return entry.windows.map((w) => Usage.windowLabel(w.name, entry.id) + " " + fmtPct(w.used_pct)).join(" · ");
  }
  if (entry.used_tokens_today === undefined || entry.used_tokens_today === null) return "-";
  const parts = [];
  const limitTokens = entry.limit_tokens_today;
  parts.push(limitTokens ? fmtNum(entry.used_tokens_today) + "/" + fmtNum(limitTokens) + " tok"
    : fmtNum(entry.used_tokens_today) + " tok");
  if (entry.used_requests_today !== undefined && entry.used_requests_today !== null) {
    const limitReq = entry.limit_requests_today;
    parts.push(limitReq ? entry.used_requests_today + "/" + limitReq + " ped" : entry.used_requests_today + " ped");
  }
  let text = parts.join(" · ");
  if (entry.used_pct !== undefined && entry.used_pct !== null) text += " (" + fmtPct(entry.used_pct) + ")";
  else if (!entry.limit_tokens_today && !entry.limit_requests_today) text += " · sem teto";
  return text;
}

// Motivo de o botao estar cinza para ESTE painel (null = clicavel).
function unavailableReason(view, id) {
  const cfg = (state.config && state.config.backends && state.config.backends[id]) || {};
  const entry = state.statusById[id];
  const chat = view.chat;
  if (cfg.enabled === false || (entry && entry.state === "off")) return "desligado";
  if (entry && entry.state === "no_key") return entry.note || "sem chave";
  if (entry && entry.state === "cooldown") {
    const until = entry.cooldown_until ? " até " + hhmm(entry.cooldown_until) : "";
    return "em pausa" + until + (entry.note ? " (" + entry.note + ")" : "");
  }
  if (cfg.paid && !chat.paid) return "pago desligado neste painel";
  if (cfg.kind === "cli" && !(typeof chat.project_dir === "string" && chat.project_dir.trim())) {
    return "sem pasta de projeto";
  }
  return null;
}

// `refresh` = "claude": a pessoa pediu (abriu o ◔ ou digitou /usage): o servidor lê o /usage do Claude agora,
// sem esperar os 15 min (ele mesmo não repete antes de 60 s). Sem isso, só repinta; o servidor decide sozinho.
async function refreshStatus(refresh) {
  if (refreshStatus.busy) {
    refreshStatus.again = true; // uma resposta terminou no meio da leitura: le de novo no fim
    if (refresh === "claude") refreshStatus.againRefresh = true;
    return;
  }
  refreshStatus.busy = true;
  refreshStatus.again = false;
  const asked = refresh === "claude" || refreshStatus.againRefresh === true;
  refreshStatus.againRefresh = false;
  try {
    const data = await api("GET", "/api/status" + (asked ? "?refresh=claude" : ""), undefined, 60000);
    const map = {};
    for (const entry of data.backends || []) map[entry.id] = entry;
    state.statusById = map;
    state.mcpBackends = Array.isArray(data.mcp_backends) ? data.mcp_backends : [];
    state.mcpWarning = typeof data.mcp_warning === "string" ? data.mcp_warning : "";
    state.statusReadAt = data.read_at || Date.now() / 1000;
    state.statusFailed = false;
  } catch (err) {
    state.statusFailed = true;
  } finally {
    refreshStatus.busy = false;
  }
  renderQuota();
  for (const view of state.views.values()) renderBackends(view);
  paintUsageReply();
  scheduleReadingPoll();
  if (refreshStatus.again) await refreshStatus();
}

// Enquanto o /usage do Claude roda (`reading`), olha de novo a cada poucos segundos até terminar.
let readingPollTimer = null;
let readingSince = 0;

function scheduleReadingPoll() {
  if (!Usage.anyReading(state.statusById) || state.statusFailed) {
    readingSince = 0;
    return;
  }
  if (!readingSince) readingSince = Date.now();
  if (Date.now() - readingSince > Usage.FAST_POLL_MAX_MS || readingPollTimer) return;
  readingPollTimer = setTimeout(() => {
    readingPollTimer = null;
    refreshStatus();
  }, Usage.FAST_POLL_MS);
}

// Hora de renovação: "HH:MM" se for hoje, "dd/mm HH:MM" se não.
function fmtRenews(epochSeconds) {
  if (typeof epochSeconds !== "number" || !Number.isFinite(epochSeconds)) return "";
  const d = new Date(epochSeconds * 1000);
  const now = new Date();
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  return sameDay ? hhmm(epochSeconds) : pad2(d.getDate()) + "/" + pad2(d.getMonth() + 1) + " " + hhmm(epochSeconds);
}

// Coluna "renova" da lista de cota: uma hora por janela (assinaturas) ou a única do backend.
function renewalText(entry) {
  if (!entry) return "";
  if (Array.isArray(entry.windows) && entry.windows.length) {
    const parts = entry.windows.filter((w) => typeof w.resets_at === "number")
      .map((w) => Usage.windowLabel(w.name, entry.id) + " " + fmtRenews(w.resets_at));
    if (parts.length) return parts.join(" · ");
  }
  return fmtRenews(entry.resets_at);
}

// Estado do backend em palavras (o saldo mesmo vem de fmtUsed).
function stateText(entry) {
  if (!entry) return "";
  if (entry.state === "off") return "desligado";
  if (entry.state === "no_key") return entry.note || "sem chave";
  if (entry.state === "cooldown") return "em pausa" + (entry.cooldown_until ? " até " + fmtRenews(entry.cooldown_until) : "");
  if (entry.state === "paid_off") return "pago (liga no chat)";
  return "";
}

// Ícone de cota da barra de arquivos: o título resume a leitura; o clique abre a lista (renderQuotaList).
function renderQuota() {
  const btn = ui.quotaBtn;
  if (!btn) return;
  let line;
  if (state.statusReadAt === null) line = state.statusFailed ? "não consegui ler o saldo" : "lendo o saldo...";
  else line = (state.statusFailed ? "erro ao atualizar; última leitura " : "saldo lido às ") + hhmm(state.statusReadAt);
  btn.title = "Cota e saldo de cada IA — " + line + ". Atualiza a cada 60 s e depois de cada resposta.";
  btn.classList.toggle("stale", state.statusFailed);
  if (ui.quotaPop) renderQuotaList();
}

// uma linha por IA (a lista do ◔ e o /usage usam esta mesma)
function quotaRows() {
  const rows = [];
  for (const id of orderedBackendIds()) {
    const cfg = state.config.backends[id] || {};
    const entry = state.statusById[id];
    const st = stateText(entry);
    // Sem leitura: a nota do servidor explica por quê (ex.: "nenhuma leitura ainda"); nunca um número inventado.
    const used = entry && entry.source === "desconhecido" && entry.note && !("windows" in entry) ? entry.note : fmtUsed(entry);
    const shown = !st ? used : (entry.state === "off" || entry.state === "no_key") ? st : st + " · " + used;
    rows.push({
      label: backendLabel(id) + (cfg.paid ? " $" : ""),
      used: Usage.withError(shown, entry),
      sub: Usage.subLines(entry).join(" · "),
      raw: Usage.rawText(entry),
      renews: renewalText(entry) || "",
      off: !!(entry && entry.state && entry.state !== "ok"),
    });
  }
  return rows;
}

function renderQuotaList() {
  const pop = ui.quotaPop;
  clear(pop);
  let head;
  if (state.statusReadAt === null) head = state.statusFailed ? "Não consegui ler o saldo." : "Lendo o saldo...";
  else head = (state.statusFailed ? "Erro ao atualizar; última leitura às " : "Saldo lido às ") + hhmm(state.statusReadAt) + ".";
  pop.append(el("div", { class: "hint", text: head }));
  const body = el("tbody");
  for (const r of quotaRows()) {
    const usedCell = el("td", { text: r.used });
    if (r.sub) usedCell.append(el("div", { class: "quota-sub", text: r.sub }));
    body.append(el("tr", { class: r.off ? "off" : "" },
      el("th", { scope: "row", text: r.label }),
      usedCell,
      el("td", { text: r.renews || "-" })));
  }
  pop.append(el("table", { class: "quota-table" },
    el("thead", null, el("tr", null, el("th", { scope: "col", text: "IA" }), el("th", { scope: "col", text: "saldo" }), el("th", { scope: "col", text: "renova" }))),
    body));
  pop.append(el("div", { class: "hint", text: "Só o que foi medido: “desconhecido” quer dizer que ninguém leu esse saldo." }));
}

function closeQuota() {
  if (ui.quotaAway) {
    document.removeEventListener("pointerdown", ui.quotaAway, true);
    ui.quotaAway = null;
  }
  if (ui.quotaPop) {
    ui.quotaPop.remove();
    ui.quotaPop = null;
  }
  if (ui.quotaBtn) ui.quotaBtn.setAttribute("aria-expanded", "false");
}

function toggleQuota() {
  if (ui.quotaPop) {
    closeQuota();
    return;
  }
  closePopup();
  ui.quotaPop = el("div", { class: "popup quota-pop", role: "dialog", "aria-label": "Cota e saldo de cada IA" });
  document.body.append(ui.quotaPop); // fora da coluna de arquivos (ela corta o que passa da borda)
  ui.quotaBtn.setAttribute("aria-expanded", "true");
  renderQuotaList();
  ui.quotaAway = (ev) => {
    if (!ui.quotaPop.contains(ev.target) && !ui.quotaBtn.contains(ev.target)) closeQuota();
  };
  document.addEventListener("pointerdown", ui.quotaAway, true);
  refreshStatus("claude"); // abriu o ◔: pede a leitura do /usage do Claude (o servidor decide se já pode)
}

async function refreshMemoryGlobal() {
  try {
    state.memoryGlobal = await api("GET", "/api/memory");
  } catch (err) {
    state.memoryGlobal = null;
  }
  const box = ui.memoryBox;
  const mem = state.memoryGlobal;
  box.textContent = mem ? (mem.label || (mem.state === "on" ? "memória ligada" : "memória desligada")) : "memória: ?";
  box.title = mem && mem.reason ? mem.reason : "Estado do ai-memory";
  for (const view of state.views.values()) renderMemory(view);
}

// ------------------------------------------------------------------ chats: dados

function displayTitle(chat) {
  if (typeof chat.title === "string" && chat.title.trim()) return chat.title;
  for (const m of chat.messages || []) {
    if (m.role === "user") {
      const text = String(m.content || "").split(/\s+/).filter(Boolean).join(" ");
      if (text) return text.length > 60 ? text.slice(0, 59) + "…" : text;
    }
  }
  return "Novo chat";
}

function backendLabel(id) {
  return id;
}

function openCount() {
  return AREA_NUMBERS.reduce((sum, n) => sum + state.areas[n].tabs.length, 0);
}

function areaOf(id) {
  for (const n of AREA_NUMBERS) if (state.areas[n].tabs.includes(id)) return n;
  return null;
}

function isVisible(view) {
  const n = areaOf(view.id);
  return n !== null && state.areas[n].active === view.id;
}

function runningCount() {
  let n = 0;
  for (const v of state.views.values()) if (v.running) n += 1;
  return n;
}

function renderOpenCount() {
  const box = ui.countBox;
  if (!box) return;
  box.textContent = "chats " + openCount() + "/" + state.maxOpen;
  box.title = "Chats abertos (nas 3 áreas, à vista ou em aba). Teto em config/local.json (max_open_chats), mudável na Engrenagem.";
}

// ------------------------------------------------------------------ grade e abas

// Layout fixo: chat 1 | leitor em cima, chat 2 | chat 3 embaixo e a coluna de arquivos à direita, de cima a baixo.
// Nada some e nada troca de lugar.
const GRID_PLACE = { 1: [1, 1, 1], reader: [1, 2, 1], 2: [2, 1, 1], 3: [2, 2, 1], files: [1, 3, 2] }; // [linha, coluna, linhas ocupadas]

function placeAreas() {
  const put = (node, key) => {
    node.style.gridRow = GRID_PLACE[key][0] + " / span " + GRID_PLACE[key][2];
    node.style.gridColumn = String(GRID_PLACE[key][1]);
  };
  for (const n of AREA_NUMBERS) put(ui.areas[n].root, n);
  put(ui.readerArea, "reader");
  put(ui.filesArea, "files");
}

function buildArea(n) {
  const root = el("section", { class: "area chat-area", "aria-label": "Chats, área " + n });
  const tabbar = el("div", { class: "tabbar", role: "tablist", "aria-label": "Abas da área " + n });
  const body = el("div", { class: "area-body" });
  const empty = el("div", { class: "empty" },
    el("p", { text: "Nenhum chat nesta área." }),
    el("button", { type: "button", text: "Novo chat", onclick: () => newChat(n) }),
    el("button", { type: "button", text: "abrir antigo…", onclick: (ev) => openOldPopup(n, ev.currentTarget) }));
  body.append(empty);
  root.append(tabbar, body);
  root.addEventListener("dragover", (ev) => {
    if (!ev.dataTransfer || !Array.from(ev.dataTransfer.types).includes(DRAG_TYPE)) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = "move";
    root.classList.add("drop-target");
  });
  root.addEventListener("dragleave", (ev) => {
    if (!root.contains(ev.relatedTarget)) root.classList.remove("drop-target");
  });
  root.addEventListener("drop", (ev) => {
    root.classList.remove("drop-target");
    if (!ev.dataTransfer) return;
    const id = ev.dataTransfer.getData(DRAG_TYPE);
    if (!id || !state.views.has(id)) return;
    ev.preventDefault();
    let index = state.areas[n].tabs.length;
    const tabEl = ev.target instanceof Element ? ev.target.closest(".tab") : null;
    if (tabEl && tabEl.dataset.id && tabEl.parentNode === tabbar) {
      const at = state.areas[n].tabs.indexOf(tabEl.dataset.id);
      if (at >= 0) index = at;
    }
    moveView(id, n, index);
  });
  ui.areas[n] = { root, tabbar, body, empty };
  return root;
}

function renderTabs(n) {
  const area = state.areas[n];
  const parts = ui.areas[n];
  clear(parts.tabbar);
  for (const id of area.tabs) {
    const view = state.views.get(id);
    if (!view) continue;
    const active = area.active === id;
    const dot = el("span", { class: "dot " + (view.unread || ""), title: view.unread === "error" ? "terminou com erro" : "resposta pronta" });
    const spin = el("span", { class: "spin" + (isBusy(view) ? " on" : "") + (!isBusy(view) && view.subRunning > 0 ? " on" : ""), "aria-hidden": "true", text: "●" });
    const main = el("button", {
      type: "button", class: "tab-main", role: "tab", "aria-selected": active ? "true" : "false",
      title: displayTitle(view.chat) + " (" + view.chat.backend + ")" + (isBusy(view) ? " - respondendo" : "") + (view.subRunning > 0 ? " - " + Sub.headline(view.subRunning) : "") + (view.unread ? " - resposta nova" : "")
        + ". Alt+Shift+1/2/3 move para a área.",
      onclick: () => setActive(n, id),
      onkeydown: (ev) => {
        if (ev.altKey && ev.shiftKey && ["1", "2", "3"].includes(ev.key)) {
          ev.preventDefault();
          moveView(id, Number(ev.key), state.areas[Number(ev.key)].tabs.length);
        }
      },
    }, dot, spin, el("span", { class: "title", text: displayTitle(view.chat) }));
    const close = el("button", {
      type: "button", class: "tab-close", "aria-label": "Fechar aba " + displayTitle(view.chat),
      title: "Fechar a aba (encerra a resposta em andamento)", text: "×",
      onclick: () => closeTab(id),
    });
    const tab = el("div", { class: "tab" + (active ? " active" : ""), draggable: true, "data-id": id }, main, close);
    tab.addEventListener("dragstart", (ev) => {
      ev.dataTransfer.setData(DRAG_TYPE, id);
      ev.dataTransfer.setData("text/plain", id);
      ev.dataTransfer.effectAllowed = "move";
      tab.classList.add("dragging");
    });
    tab.addEventListener("dragend", () => tab.classList.remove("dragging"));
    parts.tabbar.append(tab);
  }
  parts.tabbar.append(
    el("button", {
      type: "button", class: "add", title: "Novo chat (herda backend e pasta do chat em foco)", "aria-label": "Novo chat na área " + n, text: "+",
      onclick: () => newChat(n),
    }),
    el("button", {
      type: "button", class: "old", title: "Reabrir um chat salvo nesta área", "aria-label": "Abrir chat antigo na área " + n, text: "abrir antigo…",
      onclick: (ev) => openOldPopup(n, ev.currentTarget),
    }));
  parts.empty.hidden = area.tabs.length > 0;
  for (const id of area.tabs) {
    const view = state.views.get(id);
    if (!view) continue;
    if (view.panel.parentNode !== parts.body) parts.body.append(view.panel);
    const show = area.active === id;
    if (show && view.panel.hidden) {
      view.panel.hidden = false;
      restoreScroll(view);
      autosizeComposer(view);
    } else if (!show && !view.panel.hidden) {
      view.savedScroll = view.els.messages.scrollTop;
      view.panel.hidden = true;
    }
  }
}

function renderAllTabs() {
  for (const n of AREA_NUMBERS) renderTabs(n);
  renderOpenCount();
}

function setActive(n, id) {
  const area = state.areas[n];
  if (!area.tabs.includes(id)) return;
  area.active = id;
  const view = state.views.get(id);
  if (view) {
    view.unread = null;
    markSeen(view.id);
  }
  renderAllTabs();
  saveLayout();
  if (view) focusView(view);
}

function adoptActive(n) {
  const area = state.areas[n];
  if (!area.tabs.includes(area.active)) area.active = area.tabs.length ? area.tabs[area.tabs.length - 1] : null;
}

function moveView(id, toArea, index) {
  const from = areaOf(id);
  const view = state.views.get(id);
  if (!view || from === null) return;
  const src = state.areas[from];
  const dst = state.areas[toArea];
  const old = src.tabs.indexOf(id);
  src.tabs.splice(old, 1);
  let at = Math.max(0, Math.min(index, dst.tabs.length));
  if (from === toArea && old < at) at -= 1;
  dst.tabs.splice(at, 0, id);
  adoptActive(from);
  dst.active = id;
  view.unread = null;
  markSeen(view.id);
  renderAllTabs();
  saveLayout();
  if (from !== toArea) {
    api("PATCH", "/api/chats/" + id, { pane: toArea }).then((chat) => { view.chat = chat; }).catch((err) => {
      notice("Não consegui gravar a área do chat no servidor: " + err.message, "error");
    });
  }
}

async function closeTab(id) {
  const view = state.views.get(id);
  const n = areaOf(id);
  if (!view || n === null) return;
  if (view.running) {
    const answer = await askChoice({
      title: "Fechar o chat",
      message: "Este chat está respondendo. Fechar a aba interrompe a resposta (e o programa que a gera). Fechar?",
      buttons: [{ id: "close", label: "Fechar e interromper" }, { id: "cancel", label: "Cancelar" }],
      cancel: "cancel",
    });
    if (answer !== "close" || !state.views.has(id)) return;
    view.closing = true;
    if (view.ctl) view.ctl.abort();
  }
  const area = state.areas[n];
  area.tabs.splice(area.tabs.indexOf(id), 1);
  adoptActive(n);
  view.panel.remove();
  state.views.delete(id);
  if (state.focusedView === view) state.focusedView = null;
  renderAllTabs();
  saveLayout();
  try {
    await api("PATCH", "/api/chats/" + id, { pane: null });
  } catch (err) {
    if (err.status !== 404) notice("Aba fechada, mas não consegui avisar o servidor: " + err.message, "error");
  }
}

function focusView(view) {
  state.focusedView = view;
  if (ed.follow && view.chat.project_dir) setEditorRoot(view.chat.project_dir, { fromFollow: true });
}

// ------------------------------------------------------------------ painel de chat

function buildPanel(view) {
  // Cabeçalho enxuto: 1 linha com a config atual + ⚙. Tudo o mais mora no painel de config (cfgPanel).
  const cfgLine = el("button", {
    type: "button", class: "cfg-line", "aria-haspopup": "dialog", "aria-expanded": "false",
    title: "Backend, pago, só ler/pode editar e pasta deste chat",
  });
  const gearBtn = el("button", {
    type: "button", class: "cfg-gear", "aria-haspopup": "dialog", "aria-expanded": "false",
    "aria-label": "Configurar este chat", title: "Configurar este chat", text: "\u2699",
  });
  const mem = el("span", { class: "mem", title: "" });
  const cfgBar = el("div", { class: "cfg-bar" }, cfgLine, mem, gearBtn);

  const backendRow = el("div", { class: "backend-row", role: "group", "aria-label": "Backend deste chat" });
  const modelNote = el("div", { class: "cfg-model" });
  const tierBtn = el("button", {
    type: "button", class: "tier-btn", "aria-haspopup": "listbox", "aria-expanded": "false",
    title: "Nível do modelo deste chat: simples · dia a dia · parrudo · mais inteligente",
  });
  const tierTable = el("div", { class: "tier-table", role: "listbox", "aria-label": "Nível do modelo", hidden: true });
  const tierRow = el("div", { class: "cfg-row cfg-tier", hidden: true }, el("span", { class: "cfg-label", text: "nível" }), tierBtn);
  const paidBox = el("input", { type: "checkbox", "aria-label": "Liberar backends pagos neste painel" });
  const paidLabel = el("label", { class: "paid-sw", title: "Pago: só com isto ligado os backends pagos podem ser usados neste painel. Volta desligado em todo chat novo." },
    paidBox, "pago");
  const readBtn = el("button", { type: "button", class: "read", text: "só ler", title: "O agente só lê os arquivos" });
  const askBtn = el("button", { type: "button", class: "ask", text: "pode editar pedindo", title: "O agente pede a sua permissão antes de escrever, apagar, mover ou rodar um comando" });
  const editBtn = el("button", { type: "button", class: "edit", text: "pode editar sem pedir", title: "O agente altera arquivos e roda comandos da pasta do projeto sem perguntar" });
  const modeSw = el("span", { class: "mode-sw", role: "group", "aria-label": "Modo do agente" }, readBtn, askBtn, editBtn);
  const dirInput = el("input", {
    type: "text", class: "dir", list: "recent-dirs", spellcheck: false,
    placeholder: "pasta do projeto (para Claude Code / Codex)", "aria-label": "Pasta do projeto",
  });
  const dirActions = el("span", { class: "dir-actions" }, makePickButton(() => chooseDirForChat(view)));
  const dirRow = el("div", { class: "cfg-row" }, el("span", { class: "cfg-label", text: "pasta" }), dirInput, dirActions);
  const mcpBox = el("input", { type: "checkbox", "aria-label": "Ligar os conectores (Drive, Docs) neste chat" });
  const mcpWarn = el("span", { class: "mcp-warn" });
  const mcpRow = el("div", { class: "cfg-row cfg-mcp", hidden: true },
    el("label", { class: "mcp-sw", title: "Desliga o --strict-mcp-config do Claude Code neste chat" }, mcpBox, "conectores (Drive, Docs)"), mcpWarn);
  const delBtn = el("button", { type: "button", text: "apagar chat", title: "Apaga o chat do servidor (não dá para desfazer)" });
  const cfgPanel = el("div", { class: "cfg-panel", role: "dialog", "aria-label": "Configuração do chat", hidden: true },
    el("div", { class: "cfg-row cfg-backend" }, el("span", { class: "cfg-label", text: "backend" }), backendRow),
    modelNote,
    tierRow,
    tierTable,
    el("div", { class: "cfg-row" }, el("span", { class: "cfg-label", text: "uso" }), paidLabel, modeSw),
    mcpRow,
    dirRow,
    el("div", { class: "cfg-row" }, delBtn));

  const bannerText = el("span");
  const bannerClose = el("button", { type: "button", "aria-label": "Dispensar faixa", text: "x" });
  const banner = el("div", { class: "banner", role: "status", hidden: true }, bannerText, bannerClose);

  const subBar = el("div", { class: "sub-bar", role: "status", hidden: true },
    el("span", { class: "sub-bar-dot", "aria-hidden": "true" }), el("span", { class: "sub-bar-text" }));
  const messages = el("div", { class: "messages", role: "log", "aria-label": "Conversa", tabindex: "0" });
  const input = el("textarea", {
    rows: String(COMPOSER_MIN_ROWS), placeholder: "Mensagem (Enter envia, Shift+Enter quebra a linha)", "aria-label": "Mensagem",
  });
  const sendBtn = el("button", { type: "submit", text: "Enviar" });
  const stopBtn = el("button", { type: "button", text: "Parar", hidden: true, title: "Interrompe a resposta (mata o programa de CLI)" });
  const slashPop = el("div", { class: "slash-pop", role: "listbox", "aria-label": "Skills disponíveis", hidden: true });
  slashPop.addEventListener("pointerdown", (ev) => ev.preventDefault()); // clicar/arrastar a barra não tira o foco do campo
  const composer = el("form", { class: "composer" }, slashPop, input, el("div", { class: "buttons" }, sendBtn, stopBtn));

  const panel = el("div", { class: "chat-panel", hidden: true }, cfgBar, cfgPanel, banner, messages, composer);
  panel.insertBefore(subBar, messages); // "N subagentes rodando" logo acima da conversa
  view.panel = panel;
  view.els = { slashPop, mcpRow, mcpBox, mcpWarn, cfgLine, gearBtn, cfgPanel, backendRow, modelNote, tierRow, tierBtn, tierTable, dirActions, paidBox, paidLabel, readBtn, askBtn, editBtn, dirInput, mem, delBtn, banner, bannerText, subBar, messages, input, sendBtn, stopBtn };

  mcpBox.addEventListener("change", () => setMcp(view, mcpBox.checked));
  tierBtn.addEventListener("click", () => toggleTier(view));
  cfgLine.addEventListener("click", () => toggleCfg(view));
  gearBtn.addEventListener("click", () => toggleCfg(view));
  cfgPanel.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeCfg(); });
  bannerClose.addEventListener("click", () => { banner.hidden = true; });
  paidBox.addEventListener("change", async () => {
    const want = paidBox.checked;
    try {
      view.chat = await api("PATCH", "/api/chats/" + view.id, { paid: want });
    } catch (err) {
      notice("Não consegui mudar o \"pago\": " + err.message, "error");
    }
    renderControls(view);
    renderBackends(view);
  });
  readBtn.addEventListener("click", () => setMode(view, "read"));
  askBtn.addEventListener("click", () => setMode(view, "ask"));
  editBtn.addEventListener("click", () => setMode(view, "edit"));
  dirInput.addEventListener("change", () => applyProjectDir(view));
  delBtn.addEventListener("click", () => deleteChat(view.id));
  stopBtn.addEventListener("click", () => stopRun(view));
  composer.addEventListener("submit", (ev) => {
    ev.preventDefault();
    submitComposer(view);
  });
  input.addEventListener("input", () => { autosizeComposer(view); updateSlash(view); });
  input.addEventListener("click", () => updateSlash(view));
  input.addEventListener("blur", () => closeSlash(view));
  input.addEventListener("keydown", (ev) => {
    if (slashKey(view, ev)) return;
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      submitComposer(view);
    }
  });
  messages.addEventListener("scroll", () => {
    if (panel.hidden || view.restoring || messages.clientHeight === 0) return;
    view.pinned = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 40;
  });
  panel.addEventListener("focusin", () => focusView(view));
  panel.addEventListener("pointerdown", () => focusView(view));
}

function restoreScroll(view) {
  view.restoring = true;
  requestAnimationFrame(() => {
    const box = view.els.messages;
    box.scrollTop = view.pinned ? box.scrollHeight : view.savedScroll || 0;
    view.restoring = false;
  });
}

function scrollIfPinned(view) {
  if (view.pinned && !view.panel.hidden) {
    const box = view.els.messages;
    box.scrollTop = box.scrollHeight;
  }
}

function createView(chat) {
  const view = {
    id: chat.id, chat, running: false, ctl: null, unread: null, liveBackend: null, mem: null,
    pinned: true, savedScroll: 0, restoring: false, stream: null, lastAbortAt: 0, closing: false,
    editedFiles: new Set(), panel: null, els: {},
    status: null, statusEl: null, serverRunning: false, watchTimer: null,
    subagents: new Map(), subRunning: 0,
  };
  buildPanel(view);
  if (chat.memory && typeof chat.memory === "object" && chat.memory.state) {
    view.mem = { state: chat.memory.state, reason: chat.memory.reason || "", project: chat.memory.project || "" };
  }
  state.views.set(chat.id, view);
  renderControls(view);
  renderBackends(view);
  renderMemory(view);
  renderMessages(view);
  if (chat.running === true) watchServerRun(view);
  syncApprovals(view, chat.pending_approvals);
  return view;
}

// "pode editar" = pedindo (ask) ou sem pedir (edit)
function canEdit(chat) {
  return chat.mode === "ask" || chat.mode === "edit";
}

function modeLabel(mode) {
  return mode === "edit" ? "pode editar sem pedir" : mode === "ask" ? "pode editar pedindo" : "só ler";
}

// Decisão 5.3: em modo "pode editar", backend sem ferramenta de arquivos mostra "só conversa" (tools: false na config).
function chatOnly(chat, id) {
  const cfg = (state.config && state.config.backends && state.config.backends[id]) || {};
  return canEdit(chat) && cfg.tools === false;
}

// O Codex ainda não pede permissão: em "pode editar pedindo" o servidor o recusa (ou a cadeia passa para outro).
function noAsk(chat, id) {
  return chat.mode === "ask" && id === "codex";
}

function renderControls(view) {
  const { chat } = view;
  const e = view.els;
  e.paidBox.checked = !!chat.paid;
  e.paidLabel.classList.toggle("on", !!chat.paid);
  const editing = canEdit(chat);
  e.readBtn.setAttribute("aria-pressed", editing ? "false" : "true");
  e.askBtn.setAttribute("aria-pressed", chat.mode === "ask" ? "true" : "false");
  e.editBtn.setAttribute("aria-pressed", chat.mode === "edit" ? "true" : "false");
  view.panel.classList.toggle("edit-mode", editing);
  if (document.activeElement !== e.dirInput) e.dirInput.value = chat.project_dir || "";
  e.dirInput.classList.remove("bad");
  e.sendBtn.disabled = isBusy(view);
  e.stopBtn.hidden = !view.running;
  e.delBtn.disabled = view.running;
  renderCfgLine(view);
}

function renderBackends(view) {
  const row = view.els.backendRow;
  clear(row);
  const current = view.liveBackend || view.chat.backend;
  for (const id of orderedBackendIds()) {
    const cfg = state.config.backends[id] || {};
    const reason = unavailableReason(view, id);
    const active = id === current;
    const tip = [
      backendLabel(id) + (cfg.model ? " · " + cfg.model : "") + (cfg.paid ? " · pago" : ""),
      chatOnly(view.chat, id) ? "só conversa: este modelo não lê nem edita arquivos (a cadeia prefere os que têm ferramenta)" : "",
      noAsk(view.chat, id) ? "não pede: o Codex ainda não pede permissão. Escolha só ler ou pode editar sem pedir (ou outro backend)." : "",
      reason ? "indisponível: " + reason : (active ? "backend atual" : "clique para trocar (o contexto vai junto)"),
    ].filter(Boolean).join("\n");
    const btn = el("button", {
      type: "button", class: "backend-btn" + (active ? " active" : "") + (reason ? " gray" : ""),
      title: tip, "aria-pressed": active ? "true" : "false",
      disabled: !!reason && !active,
      onclick: () => switchBackend(view, id),
    }, el("span", { class: "b-name", text: backendLabel(id) + (cfg.paid ? " $" : "") }),
      chatOnly(view.chat, id) ? el("span", { class: "b-chat-only", text: "só conversa" }) : null,
      noAsk(view.chat, id) ? el("span", { class: "b-chat-only", text: "não pede" }) : null);
    if (reason && !active) btn.setAttribute("aria-disabled", "true");
    row.append(btn);
  }
  renderCfgLine(view);
}

// ---- nível do modelo deste chat (Story 10.2): seletor com a comparação dos 4 níveis do backend atual

function currentBackendId(view) {
  return view.liveBackend || view.chat.backend;
}

// O nível que vale AGORA neste backend (o escolhido, ou o mais próximo abaixo quando ele não existe/está cinza).
function tierInUse(view) {
  return Models.resolve(state.models, currentBackendId(view), view.chat.tier);
}

function renderTier(view) {
  const e = view.els;
  const id = currentBackendId(view);
  const list = Models.options(state.models, id);
  e.tierRow.hidden = !list.length; // FCC (e backend sem tabela): sem seletor
  if (!list.length) {
    view.tierOpen = false;
    e.tierTable.hidden = true;
    return;
  }
  const inUse = tierInUse(view);
  const cfg = (state.config && state.config.backends[id]) || {};
  e.tierBtn.textContent = (inUse ? Models.rowText(inUse.option) + (inUse.stepped ? " (desceu de " + Models.tierName(inUse.asked) + ")" : "")
    : "padrão do ⚙ — " + (cfg.model || "padrão do backend")) + (cfg.paid ? " $" : "") + (view.tierOpen ? " ▴" : " ▾");
  e.tierBtn.setAttribute("aria-expanded", view.tierOpen ? "true" : "false");
  e.tierTable.hidden = !view.tierOpen;
  if (!view.tierOpen) return;
  clear(e.tierTable);
  const paid = !!cfg.paid;
  e.tierTable.append(el("div", { class: "tier-head" },
    el("span", { text: "nível" }), el("span", { text: "modelo" + (paid ? " ($ = pago)" : "") }), el("span", { text: "para quê" })));
  const pick = (tier, selected, enabled, cells, note) => {
    const btn = el("button", {
      type: "button", class: "tier-row" + (selected ? " active" : "") + (enabled ? "" : " gray"), role: "option",
      "aria-selected": selected ? "true" : "false", disabled: !enabled, title: note || "",
      onclick: () => setTier(view, tier),
    }, ...cells.map((c) => el("span", { text: c })));
    if (!enabled) btn.setAttribute("aria-disabled", "true");
    if (note) btn.append(el("span", { class: "tier-note", text: note }));
    e.tierTable.append(btn);
  };
  pick(null, !view.chat.tier || !inUse, true,
    ["padrão do ⚙", (cfg.model || "padrão do backend") + (paid ? " $" : ""), "o modelo do ⚙ (vale para chat sem nível)"], "");
  for (const row of Models.comparison(state.models, id, paid)) {
    pick(row.tier, !!inUse && inUse.tier === row.tier, row.selectable,
      [row.name, row.label + (row.paid ? " $" : ""), row.purpose], row.note);
  }
}

async function loadModels() {
  try {
    const data = await api("GET", "/api/models");
    state.models = data && typeof data === "object" && !Array.isArray(data) ? data : {};
  } catch (err) {
    // sem a tabela a tela só não oferece o seletor (o chat segue com o padrão do ⚙)
  }
}

function toggleTier(view) {
  view.tierOpen = !view.tierOpen;
  renderTier(view);
  if (view.tierOpen) loadModels().then(() => { if (view.tierOpen) renderTier(view); }); // medição nova (python -m cockpit models --probe)
}

async function setTier(view, tier) {
  if ((view.chat.tier || null) === tier) {
    view.tierOpen = false;
    renderTier(view);
    return;
  }
  try {
    view.chat = await api("PATCH", "/api/chats/" + view.id, { tier });
    const inUse = tierInUse(view);
    addNote(view, inUse
      ? "nível: " + Models.rowText(inUse.option) + ". Vale a partir da próxima mensagem; a conversa continua na mesma sessão."
      : "nível: padrão do ⚙. Vale a partir da próxima mensagem.", "info");
  } catch (err) {
    notice("Não consegui mudar o nível: " + err.message, "error");
  }
  view.tierOpen = false;
  renderControls(view);
}

function folderName(dir) {
  const parts = String(dir || "").replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

// A linha mostra o estado REAL: se o fallback respondeu por outro backend, é esse que aparece.
function renderCfgLine(view) {
  const e = view.els;
  if (!e.cfgLine || !state.config) return;
  const id = view.liveBackend || view.chat.backend;
  const cfg = state.config.backends[id] || {};
  const parts = [backendLabel(id), cfg.paid ? "pago" : "grátis"];
  const shownModel = view.liveModel || view.chat.model || cfg.model || "";
  const inUse = tierInUse(view);
  if (view.chat.tier && inUse) parts.push(Models.tierName(inUse.tier));
  if (shownModel && Models.options(state.models, id).length) parts.push(Models.modelLabel(state.models, id, shownModel));
  if (view.chat.paid) parts.push("pago liberado");
  parts.push(modeLabel(view.chat.mode));
  if (chatOnly(view.chat, id)) parts.push("só conversa");
  if (noAsk(view.chat, id)) parts.push("não pede permissão");
  const always = Array.isArray(view.chat.allow_always) ? view.chat.allow_always : [];
  if (always.length) parts.push("sempre: " + always.map((k) => APPROVAL_KIND_LABEL[k] || k).join(", "));
  const hasMcp = state.mcpBackends.includes(id);
  if (hasMcp && view.chat.mcp === true) parts.push("conectores");
  parts.push(folderName(view.chat.project_dir) || "sem pasta");
  e.mcpRow.hidden = !state.mcpBackends.includes(view.chat.backend);
  e.mcpBox.checked = view.chat.mcp === true;
  e.mcpWarn.textContent = state.mcpWarning;
  e.cfgLine.textContent = parts.join(" · ");
  e.cfgLine.classList.toggle("edit", canEdit(view.chat));
  e.cfgLine.classList.toggle("running", isBusy(view)); // ponto animado enquanto responde
  const fellBack = !!view.liveBackend && view.liveBackend !== view.chat.backend;
  const model = view.liveModel || (view.liveBackend ? cfg.model : (view.chat.model || cfg.model)) || "";
  const nextModel = inUse && view.chat.tier ? inUse.option.model : "";
  e.modelNote.textContent = "modelo: " + (model || "padrão do backend") + (fellBack ? " (resposta atual, por fallback)" : "")
    + (nextModel && nextModel !== model ? " · próxima mensagem: " + inUse.option.label : "");
  renderTier(view);
  e.cfgLine.title = (view.chat.project_dir || "sem pasta de projeto") + "\nclique para trocar backend, pago, modo ou pasta";
}

// Painel de config: um aberto por vez; fecha com Esc, clique fora ou no próprio ícone.
function closeCfg() {
  if (ui.cfgAway) {
    document.removeEventListener("pointerdown", ui.cfgAway, true);
    ui.cfgAway = null;
  }
  if (ui.cfgView) {
    const e = ui.cfgView.els;
    e.cfgPanel.hidden = true;
    e.cfgLine.setAttribute("aria-expanded", "false");
    e.gearBtn.setAttribute("aria-expanded", "false");
    ui.cfgView = null;
  }
}

function toggleCfg(view) {
  const wasOpen = ui.cfgView === view;
  closeCfg();
  if (wasOpen) return;
  closePopup();
  closeQuota();
  const e = view.els;
  e.cfgPanel.hidden = false;
  e.cfgLine.setAttribute("aria-expanded", "true");
  e.gearBtn.setAttribute("aria-expanded", "true");
  ui.cfgView = view;
  renderBackends(view);
  renderControls(view);
  ui.cfgAway = (ev) => {
    if (!e.cfgPanel.contains(ev.target) && !e.cfgLine.contains(ev.target) && !e.gearBtn.contains(ev.target)) closeCfg();
  };
  document.addEventListener("pointerdown", ui.cfgAway, true);
}

// ---- "/" no campo: lista as skills da pasta do chat (GET /api/skills). Tab/Enter completam, Esc fecha.

// Lista do "/" (Story 9.5): GET /api/commands?chat=<id> (comandos do Claude Code, skills e comandos do cockpit).
// A lista depende do chat (backend e pasta); fica guardada por 30 s por chat+backend+pasta.
// Story 10.0: o "/" abre na hora. A última lista de cada chat+backend+pasta fica guardada na memória da
// página e no localStorage (try/catch; sem ele só não sobrevive ao recarregar); `commandsCached` devolve na
// hora, e `commandsFor` atualiza em segundo plano e o menu aberto se refaz se a lista mudou.
// COMMANDS-CACHE-BEGIN
const COMMANDS_STORE_KEY = "cockpit.commands.v1";
const COMMANDS_STORE_MAX = 40; // chats+pastas guardados no navegador (os mais recentes)
const commandsMem = new Map(); // chave -> lista

function commandsKey(view) {
  return view.id + "|" + view.chat.backend + "|" + (view.chat.project_dir || "");
}

function commandsStoreRead() {
  try {
    const data = JSON.parse(lsGet(COMMANDS_STORE_KEY) || "{}");
    return data && typeof data === "object" && !Array.isArray(data) ? data : {};
  } catch (err) {
    return {};
  }
}

function commandsCached(view) {
  const key = commandsKey(view);
  if (commandsMem.has(key)) return commandsMem.get(key);
  const hit = commandsStoreRead()[key];
  if (hit && Array.isArray(hit.list) && hit.list.length) {
    commandsMem.set(key, hit.list);
    return hit.list;
  }
  return null;
}

// Guarda a lista nova; devolve true se ela difere da que estava guardada.
function commandsRemember(view, list) {
  const key = commandsKey(view);
  const before = commandsCached(view);
  const changed = !before || JSON.stringify(before) !== JSON.stringify(list);
  commandsMem.set(key, list);
  if (changed) {
    const data = commandsStoreRead();
    delete data[key]; // reinsere no fim: o mais recente
    data[key] = { at: Date.now(), list };
    const keys = Object.keys(data);
    for (const old of keys.slice(0, Math.max(0, keys.length - COMMANDS_STORE_MAX))) delete data[old];
    lsSet(COMMANDS_STORE_KEY, JSON.stringify(data));
  }
  return changed;
}
// COMMANDS-CACHE-END

function commandsFor(view) {
  const key = commandsKey(view);
  const hit = state.skillCache.get(key);
  if (hit && Date.now() - hit.at < COMMANDS_TTL_MS) return hit.promise;
  const promise = api("GET", "/api/commands?chat=" + encodeURIComponent(view.id)).then((list) => {
    list = Array.isArray(list) ? list : [];
    if (list.length) commandsRemember(view, list);
    return list;
  });
  state.skillCache.set(key, { at: Date.now(), promise });
  promise.catch(() => { if (state.skillCache.get(key) && state.skillCache.get(key).promise === promise) state.skillCache.delete(key); });
  return promise;
}

function closeSlash(view) {
  const e = view.els;
  if (!e.slashPop) return;
  e.slashPop.hidden = true;
  clear(e.slashPop);
  view.slash = null;
  if (state.slashView === view) state.slashView = null;
}

// Primeira palavra do campo, se o texto começa com "/" e o cursor ainda está nela.
function slashToken(ta) {
  const v = ta.value;
  if (!v.startsWith("/")) return null;
  const caret = ta.selectionStart;
  if (/\s/.test(v.slice(0, caret))) return null;
  const m = /^\/(\S*)/.exec(v);
  return { query: v.slice(1, caret), end: m[0].length };
}

async function updateSlash(view) {
  const ta = view.els.input;
  const tok = slashToken(ta);
  if (!tok) {
    closeSlash(view);
    return;
  }
  const cached = commandsCached(view);
  if (cached) {
    showSlash(view, cached); // na hora, sem esperar o servidor
    const fresh = state.skillCache.get(commandsKey(view));
    if (!fresh || Date.now() - fresh.at >= COMMANDS_TTL_MS) { // atualiza em segundo plano; refaz o menu se mudou
      const before = JSON.stringify(cached);
      commandsFor(view).then((list) => {
        if (JSON.stringify(list) !== before && view.slash && slashToken(ta)) showSlash(view, list);
      }).catch(() => { /* sem rede: segue com a lista guardada */ });
    }
    return;
  }
  let list;
  try {
    list = await commandsFor(view);
  } catch (err) {
    closeSlash(view);
    return;
  }
  showSlash(view, list);
}

function showSlash(view, list) {
  const ta = view.els.input;
  const now = slashToken(ta); // o texto pode ter mudado durante a espera
  if (!now || document.activeElement !== ta) {
    if (!now) closeSlash(view);
    return;
  }
  const items = window.CockpitCommands.filter(list, now.query);
  if (!items.length) {
    closeSlash(view);
    return;
  }
  const same = (a, b) => a && b && a.name === b.name && a.source === b.source;
  const keep = view.slash && view.slash.items[view.slash.index] ? view.slash.items[view.slash.index] : null;
  let at = keep ? items.findIndex((s) => same(s, keep)) : -1;
  const exact = items.findIndex((s) => s.name === now.query); // nome inteiro digitado: ele é o marcado
  if (exact >= 0 && (at < 0 || items[at].name !== now.query)) at = exact;
  view.slash = { items, index: at >= 0 ? at : 0 };
  state.slashView = view;
  renderSlash(view);
}

function renderSlash(view) {
  const pop = view.els.slashPop;
  clear(pop);
  let section = null;
  view.slash.items.forEach((s, i) => {
    if (s.source !== section) {
      section = s.source;
      pop.append(el("div", { class: "slash-head", role: "presentation", text: window.CockpitCommands.sectionLabel(section) }));
    }
    const off = !s.works;
    const row = el("div", {
      class: "slash-item" + (i === view.slash.index ? " active" : "") + (off ? " off" : ""), role: "option",
      "aria-selected": i === view.slash.index ? "true" : "false", "aria-disabled": off ? "true" : "false",
      title: s.why || "",
    },
      el("span", { class: "slash-name", text: "/" + s.name }),
      off ? el("span", { class: "slash-src off", text: s.why }) : (s.scope ? el("span", { class: "slash-src " + s.scope, text: s.scope }) : null),
      el("span", { class: "slash-desc", text: s.description || "" }));
    row.addEventListener("pointerdown", (ev) => { ev.preventDefault(); completeSlash(view, i); }); // preventDefault: o campo não perde o foco
    pop.append(row);
  });
  pop.hidden = false;
  const active = pop.querySelector(".slash-item.active");
  if (active) active.scrollIntoView({ block: "nearest" });
}

function completeSlash(view, index) {
  const ta = view.els.input;
  const s = view.slash && view.slash.items[index];
  const tok = slashToken(ta);
  if (!s || !tok) return;
  if (!s.works) {
    // cinza: não completa e não envia nada; só explica por quê
    notice("/" + s.name + ": " + s.why + ". Nada foi enviado.");
    ta.focus();
    return;
  }
  const rest = ta.value.slice(tok.end);
  const head = "/" + s.name + " ";
  ta.value = head + rest.replace(/^\s+/, "");
  ta.setSelectionRange(head.length, head.length);
  closeSlash(view);
  autosizeComposer(view);
  ta.focus();
}

// Teclas com a lista aberta. Devolve true se a tecla foi consumida (Enter NÃO envia nesse caso).
function slashKey(view, ev) {
  const sl = view.slash;
  if (!sl || view.els.slashPop.hidden || !sl.items.length) return false;
  if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
    ev.preventDefault();
    const n = sl.items.length;
    sl.index = (sl.index + (ev.key === "ArrowDown" ? 1 : n - 1)) % n;
    renderSlash(view);
    return true;
  }
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
    // o nome já está inteiro no campo (ex.: "/usage"): Enter envia/roda; senão, completa o item marcado
    const typed = view.els.input.value.trim();
    if (sl.items.some((s) => typed === "/" + s.name)) return false;
  }
  if ((ev.key === "Tab" && !ev.shiftKey) || (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing)) {
    ev.preventDefault();
    completeSlash(view, sl.index);
    return true;
  }
  if (ev.key === "Escape") {
    ev.preventDefault();
    ev.stopPropagation();
    closeSlash(view);
    return true;
  }
  return false;
}

// ---- comandos do cockpit (/usage /clear /model /cost /context /compact): o servidor ou a tela fazem, o modelo não é chamado

function localReply(view, command, text) {
  addMessage(view, "system", text, "/" + command + " · comando do cockpit (não fica no histórico)");
  view.pinned = true;
  scrollIfPinned(view);
}

function fmtTokens(n) {
  return Number(n).toLocaleString("pt-BR");
}

function costText(view) {
  const per = new Map();
  let answers = 0;
  let measured = 0;
  for (const m of view.chat.messages || []) {
    if (m.role !== "assistant") continue;
    answers += 1;
    if (!m.tokens || typeof m.tokens.input !== "number") continue;
    measured += 1;
    const key = (m.backend || "?") + (m.model ? " (" + m.model + ")" : "");
    const acc = per.get(key) || { input: 0, output: 0, n: 0 };
    acc.input += m.tokens.input;
    acc.output += m.tokens.output;
    acc.n += 1;
    per.set(key, acc);
  }
  if (!answers) return "Este chat ainda não tem respostas, então não há tokens para somar.";
  let totalIn = 0;
  let totalOut = 0;
  const lines = [];
  for (const [key, acc] of per) {
    totalIn += acc.input;
    totalOut += acc.output;
    lines.push(key + ": " + fmtTokens(acc.input) + " de entrada · " + fmtTokens(acc.output) + " de saída (" + acc.n + " resposta(s))");
  }
  const head = "Tokens deste chat: " + fmtTokens(totalIn) + " de entrada · " + fmtTokens(totalOut) + " de saída.";
  const tail = measured < answers ? "\n" + (answers - measured) + " resposta(s) sem medida (o backend não informou os tokens)." : "";
  return head + (lines.length ? "\n" + lines.join("\n") : "") + tail;
}

function contextText(view) {
  let chars = 0;
  let count = 0;
  for (const m of view.chat.messages || []) {
    if (m.role !== "user" && m.role !== "assistant") continue;
    chars += String(m.content || "").length;
    count += 1;
  }
  if (!count) return "O histórico deste chat está vazio.";
  return "Histórico guardado pelo cockpit: " + count + " mensagem(ns), " + fmtTokens(chars) + " caracteres, cerca de " + fmtTokens(Math.round(chars / 4))
    + " tokens (estimativa: 1 token ≈ 4 caracteres). É o que um backend HTTP recebe a cada pedido; o Claude Code e o Codex guardam a própria sessão, que também inclui instruções, skills e ferramentas e costuma ser maior.";
}

// O texto do /usage com o que está em `state` agora (sem chamar o servidor).
function usageSnapshot() {
  const head = state.statusReadAt === null ? "Não consegui ler o saldo agora." : "Cota e saldo lidos às " + hhmm(state.statusReadAt) + (state.statusFailed ? " (a última atualização falhou)." : ".");
  const rows = quotaRows();
  const lines = rows.map((r) => r.label + ": " + r.used + (r.renews ? " · renova " + r.renews : "") + (r.sub ? " — " + r.sub : ""));
  const raw = rows.map((r) => r.raw).find((t) => t) || "";
  return { text: head + "\n" + lines.join("\n") + "\nSó o que foi medido: “desconhecido” quer dizer que ninguém leu esse saldo.", raw };
}

async function usageText() {
  await refreshStatus("claude");
  return usageSnapshot();
}

// A resposta do /usage no chat fica "ao vivo" até a leitura do Claude terminar (reading = false): repinta a cada leitura.
function paintUsageReply() {
  const live = ui.usageLive;
  if (!live) return;
  if (!live.box.isConnected) {
    ui.usageLive = null;
    return;
  }
  const snap = usageSnapshot();
  live.body.textContent = snap.text;
  if (live.pre) {
    live.pre.remove();
    live.pre = null;
  }
  if (snap.raw) {
    live.pre = el("pre", { class: "usage-raw", text: snap.raw }); // texto cru do /usage: só como texto, nunca HTML
    live.box.append(live.pre);
  }
  if (!Usage.anyReading(state.statusById)) ui.usageLive = null;
}

async function showUsageReply(view) {
  await usageText(); // pede a leitura e atualiza o estado; o texto sai do paintUsageReply
  const reply = addMessage(view, "system", "", "/usage · comando do cockpit (não fica no histórico)");
  ui.usageLive = { box: reply.box, body: reply.body, pre: null };
  paintUsageReply();
  view.pinned = true;
  scrollIfPinned(view);
  scheduleReadingPoll();
}

// /clear e /compact: o servidor guarda a conversa antiga em outro chat (abrir antigo…) e devolve este chat novo
async function resetConversation(view, name) {
  if (isBusy(view)) {
    addNote(view, "/" + name + ": espere a resposta terminar (ou aperte Parar).", "warn");
    return;
  }
  try {
    const res = await api("POST", "/api/chats/" + view.id + "/command", { name }, 60000);
    view.chat = res.chat;
    view.liveBackend = null;
    view.mem = null;
    view.savedScroll = 0;
    renderMessages(view);
    renderControls(view);
    renderMemory(view);
    renderAllTabs();
    addNote(view, res.message, "info");
  } catch (err) {
    addNote(view, "/" + name + ": " + err.message, "error");
  }
}

async function runLocalCommand(view, name) {
  if (name === "usage") await showUsageReply(view);
  else if (name === "cost") localReply(view, name, costText(view));
  else if (name === "context") localReply(view, name, contextText(view));
  else if (name === "model") {
    if (ui.cfgView !== view) toggleCfg(view);
    await loadModels();
    if (Models.options(state.models, currentBackendId(view)).length) {
      view.tierOpen = true;
      renderTier(view);
      addNote(view, "Abri o seletor de nível deste chat: simples · dia a dia · parrudo · mais inteligente (a tabela compara os quatro).", "info");
    } else {
      addNote(view, "Este backend não tem níveis de modelo (o modelo é o que o ⚙ ou o FCC configura). Abri o ⚙ para trocar de backend.", "info");
    }
  } else if (name === "clear" || name === "compact") await resetConversation(view, name);
}

// Campo de escrita: 2 linhas, cresce sozinho até 4 e depois rola por dentro; volta a 2 ao enviar.
function autosizeComposer(view) {
  const ta = view.els.input;
  if (view.panel.hidden || !ta.isConnected) return;
  const cs = window.getComputedStyle(ta);
  const lh = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.4;
  const pad = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
  const border = parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
  ta.style.height = "auto";
  const content = ta.scrollHeight; // conteúdo + padding
  const min = lh * COMPOSER_MIN_ROWS + pad;
  const max = lh * COMPOSER_MAX_ROWS + pad;
  ta.style.height = (Math.min(Math.max(content, min), max) + border) + "px";
  ta.style.overflowY = content > max + 1 ? "auto" : "hidden";
}

function renderMemory(view) {
  const box = view.els.mem;
  const mem = view.mem || state.memoryGlobal;
  if (!mem) {
    box.textContent = "memória: ?";
    box.className = "mem";
    box.title = "estado da memória ainda não lido";
    return;
  }
  const on = mem.state === "on";
  box.textContent = mem.label || (on ? "memória ligada" : mem.state === "no_folder" ? "memória: sem pasta" : "memória desligada");
  box.className = "mem " + (on ? "on" : "off");
  const bits = [];
  if (mem.project) bits.push("projeto " + mem.project);
  if (mem.chars) bits.push(mem.chars + " caracteres injetados");
  if (mem.reason) bits.push(mem.reason);
  box.title = bits.join(" · ") || "ai-memory";
}

async function switchBackend(view, id) {
  if (id === view.chat.backend && !view.liveBackend) return;
  const cfg = state.config.backends[id] || {};
  const fields = { backend: id };
  if (cfg.model) fields.model = cfg.model;
  try {
    view.chat = await api("PATCH", "/api/chats/" + view.id, fields);
    view.liveBackend = null;
    view.liveModel = null;
    addNote(view, "backend trocado para " + id + "; o contexto da conversa vai junto na próxima mensagem", "info");
  } catch (err) {
    notice("Não consegui trocar o backend: " + err.message, "error");
  }
  renderBackends(view);
  renderTabs(areaOf(view.id));
}

async function setMcp(view, on) {
  try {
    view.chat = await api("PATCH", "/api/chats/" + view.id, { mcp: on });
    addNote(view, on ? "conectores ligados (Drive, Docs): leitura apenas; custa mais tokens por volta" : "conectores desligados", on ? "warn" : "info");
  } catch (err) {
    notice("Não consegui mudar os conectores: " + err.message, "error");
  }
  renderCfgLine(view);
}

async function setMode(view, mode) {
  if (view.chat.mode === mode) return;
  try {
    view.chat = await api("PATCH", "/api/chats/" + view.id, { mode });
    const notes = {
      read: "modo: só ler",
      ask: "modo: pode editar pedindo (o agente pede a sua permissão a cada escrita, exclusão ou comando)",
      edit: "modo: pode editar sem pedir (o agente pode alterar arquivos da pasta)",
    };
    addNote(view, notes[mode] || "modo: " + mode, mode === "edit" ? "warn" : "info");
  } catch (err) {
    notice("Não consegui mudar o modo: " + err.message, "error");
  }
  renderControls(view);
}

// Diálogo de pasta do Windows (servidor local). O pedido fica aberto enquanto o diálogo está na tela
// (até 10 min): por isso NÃO passa pela fila `api` (travaria o resto da tela) e conta como 1 das 6
// conexões do navegador (ver MAX_STREAMS). Devolve o caminho ou null (cancelou/recusado: o aviso já saiu).
async function pickFolder() {
  if (ui.picking) {
    notice("Já há um diálogo de pasta aberto (olhe a janela do Windows).", "error");
    return null;
  }
  if (runningCount() >= MAX_STREAMS) {
    notice("Respostas demais em andamento para abrir o diálogo agora (limite de 6 conexões do navegador). Espere uma terminar.", "error");
    return null;
  }
  ui.picking = true;
  renderPickButtons();
  try {
    const data = await rawRequest("POST", "/api/pick-folder", {}, PICK_TIMEOUT_MS);
    if (data && typeof data.path === "string" && data.path) {
      state.lastPicked = data.path;
      return data.path;
    }
    return null;
  } catch (err) {
    notice(err.message, "error", 20000);
    return null;
  } finally {
    ui.picking = false;
    renderPickButtons();
  }
}

function renderPickButtons() {
  for (const btn of document.querySelectorAll("button.pick-btn")) {
    btn.textContent = ui.picking ? "escolhendo…" : "escolher…";
    btn.setAttribute("aria-busy", ui.picking ? "true" : "false");
  }
}

function makePickButton(onPick) {
  return el("button", {
    type: "button", class: "pick-btn", text: "escolher…",
    title: "Abre a janela de pastas do Windows", onclick: onPick,
  });
}

async function chooseDirForChat(view) {
  const path = await pickFolder();
  if (!path || !state.views.has(view.id)) return;
  view.els.dirInput.value = path;
  await applyProjectDir(view);
}

// O envio foi recusado porque o chat é de CLI e não tem pasta: mostra o painel e abre o seletor.
async function askForFolder(view) {
  if (ui.cfgView !== view) toggleCfg(view);
  await chooseDirForChat(view);
}

async function refreshLastPicked() {
  try {
    const data = await api("GET", "/api/pick-folder/last");
    state.lastPicked = data && typeof data.path === "string" && data.path ? data.path : null;
  } catch (err) {
    state.lastPicked = null; // servidor sem a rota ou fora do ar: cai para "sem pasta padrão"
  }
}

async function applyProjectDir(view) {
  const input = view.els.dirInput;
  const value = input.value.trim();
  if ((view.chat.project_dir || "") === value) return;
  if (value) {
    try {
      await api("GET", "/api/files?root=" + encodeURIComponent(value) + "&path=");
    } catch (err) {
      input.value = view.chat.project_dir || "";
      input.classList.add("bad");
      input.title = "Pasta não aceita: " + value + " (" + err.message + ")";
      notice("Pasta não aceita: " + value + " — " + err.message + ". O painel segue com "
        + (view.chat.project_dir ? view.chat.project_dir : "nenhuma pasta") + ".", "error", 30000);
      return;
    }
  }
  try {
    view.chat = await api("PATCH", "/api/chats/" + view.id, { project_dir: value || null });
    if (value) addRecentDir(value);
  } catch (err) {
    notice("Não consegui gravar a pasta: " + err.message, "error");
  }
  renderControls(view);
  renderBackends(view);
  if (state.focusedView === view) focusView(view);
}

async function deleteChat(id) {
  const view = state.views.get(id);
  if (view && view.running) {
    notice("Este chat está respondendo. Pare a resposta antes de apagar.", "error");
    return;
  }
  const answer = await askChoice({
    title: "Apagar o chat",
    message: "Apagar este chat do servidor? Isso não pode ser desfeito.",
    buttons: [{ id: "delete", label: "Apagar" }, { id: "cancel", label: "Cancelar" }],
    cancel: "cancel",
  });
  if (answer !== "delete") return;
  try {
    await api("DELETE", "/api/chats/" + id);
  } catch (err) {
    notice(err.status === 409 ? "Chat ocupado: espere a resposta terminar (ou pare) e tente de novo." : "Não consegui apagar: " + err.message, "error");
    return;
  }
  if (view) {
    const n = areaOf(id);
    if (n !== null) {
      const area = state.areas[n];
      area.tabs.splice(area.tabs.indexOf(id), 1);
      adoptActive(n);
    }
    view.panel.remove();
    state.views.delete(id);
    renderAllTabs();
    saveLayout();
  }
  notice("Chat apagado.");
}

// ------------------------------------------------------------------ mensagens na tela

function addMessage(view, role, text, metaText) {
  const body = el("div", { class: "body", text });
  const box = el("div", { class: "msg " + role });
  if (metaText) box.append(el("div", { class: "meta", text: metaText }));
  box.append(body);
  view.els.messages.append(box);
  return { box, body };
}

function addNote(view, text, kind) {
  const note = el("div", { class: "note " + (kind || "info"), text });
  view.els.messages.append(note);
  scrollIfPinned(view);
  return note;
}

function metaFor(msg) {
  const parts = [];
  if (msg.backend) parts.push(msg.backend);
  if (msg.model) parts.push(msg.model);
  if (msg.tokens && (msg.tokens.input || msg.tokens.output)) parts.push(msg.tokens.input + " entrada / " + msg.tokens.output + " saída tokens");
  if (msg.role === "assistant" && typeof msg.elapsed_ms === "number") parts.push(fmtElapsed(msg.elapsed_ms));
  return parts.join(" · ");
}

// Faixa de troca (decisão 5.2): o modelo que entrou e, se o nível pedido não existe lá, de qual nível desceu.
function fallbackTierText(view, ev) {
  if (!ev.model) return "";
  let text = " — entrou: " + Models.modelLabel(state.models, ev.to, ev.model);
  const asked = view.chat.tier;
  if (asked && ev.tier && ev.tier !== asked) text += " (" + Models.tierName(asked) + " não existe aqui; usou " + Models.tierName(ev.tier) + ")";
  else if (asked && !ev.tier) text += " (padrão do backend)";
  else if (ev.tier) text += " (" + Models.tierName(ev.tier) + ")";
  return text;
}

function eventText(ev) {
  const when = ev.ts ? " — " + hhmm(Date.parse(ev.ts) / 1000) : "";
  if (ev.type === "fallback") return "trocou de " + ev.from + " para " + ev.to + " — " + (ev.reason || "sem motivo") + when
    + (ev.model ? " — entrou: " + Models.modelLabel(state.models, ev.to, ev.model) : "");
  if (ev.type === "handoff") return "contexto passado de " + ev.from + " para " + ev.to + " (" + (ev.reason || "") + ")";
  return "erro: " + (ev.reason || "sem detalhe") + when;
}

function renderMessages(view) {
  const box = view.els.messages;
  clear(box);
  view.subagents = new Map(); // o `clear` levou os cartões junto
  const events = (view.chat.events || []).slice();
  let ei = 0;
  const emit = (ev) => {
    if (ev.type === "subagent") {
      renderSubagent(view, Sub.settleEvent(ev, view.chat.running === true)); // "rodando" sobrado de servidor morto = parado
      return;
    }
    const kind = ev.type === "error" ? "error" : ev.type === "fallback" ? "warn" : "info";
    box.append(el("div", { class: "note " + kind, text: eventText(ev) }));
  };
  for (const msg of view.chat.messages || []) {
    while (ei < events.length && events[ei].ts && msg.ts && events[ei].ts <= msg.ts) emit(events[ei++]);
    const role = ["user", "assistant", "system"].includes(msg.role) ? msg.role : "system";
    addMessage(view, role, String(msg.content || ""), role === "user" ? "" : metaFor(msg));
  }
  while (ei < events.length) emit(events[ei++]);
  updateSubagentBar(view);
  view.pinned = true;
  scrollIfPinned(view);
}

// ------------------------------------------------------------------ aviso de "rodando" (Story 9.4)
// O servidor manda `status` {phase, detail, since[, from]} (since = epoch em segundos do início da fase). A tela mostra uma
// linha no fim do chat: ícone girando + texto + tempo contando. Fase que a tela não conhece mostra o `detail` com o tempo
// (a 9.7 acrescenta "aguardando você" sem mexer aqui). O tempo total fica na resposta ("42 s") e vem salvo no servidor.

// respondendo agora: stream desta página aberto, ou resposta em andamento no servidor (página recarregada no meio)
function isBusy(view) {
  return view.running || view.serverRunning;
}

const { fmtElapsed, statusLine } = window.CockpitStatus;
const Usage = window.CockpitUsage;
const Sub = window.CockpitSubagents;
const Models = window.CockpitModels;

function renderStatus(view) {
  const box = view.statusEl;
  const st = view.status;
  if (!box || !st) return;
  const text = statusLine(st, Date.now() / 1000);
  if (text === null) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.classList.toggle("stopped", st.phase === "parado");
  box.querySelector(".status-text").textContent = text;
  box.title = st.detail ? st.phase + " · " + st.detail : st.phase;
}

function setStatus(view, st) {
  view.status = { phase: String(st.phase || ""), detail: st.detail || "", since: Number(st.since) || Date.now() / 1000, from: st.from || null };
  startStatusTicker();
  if (!view.statusEl) {
    view.statusEl = el("div", { class: "msg assistant status-line", role: "status" },
      el("span", { class: "status-spin", "aria-hidden": "true" }), el("span", { class: "status-text" }));
    view.els.messages.append(view.statusEl);
  }
  renderStatus(view);
  placeStatus(view);
}

function hideStatus(view) {
  if (view.statusEl) view.statusEl.hidden = true;
}

function clearStatus(view) {
  if (view.statusEl) view.statusEl.remove();
  view.statusEl = null;
  view.status = null;
}

// a linha de aviso fica sempre por último (depois das notas e do texto que chegou)
function placeStatus(view) {
  const box = view.statusEl;
  if (!box || box.hidden) return;
  if (box.parentNode === view.els.messages && box !== view.els.messages.lastElementChild) view.els.messages.append(box);
  scrollIfPinned(view);
}

let statusTicker = null;

function startStatusTicker() {
  if (statusTicker) return;
  statusTicker = setInterval(() => {
    for (const view of state.views.values()) {
      if (view.statusEl && view.status) renderStatus(view);
      tickSubagents(view);
    }
  }, 1000);
}

// ---- "terminou e ainda não olhei": guarda no navegador quando ele viu cada chat pela última vez

function loadSeen() {
  try {
    const data = JSON.parse(lsGet(LS_SEEN) || "{}");
    return data && typeof data === "object" ? data : {};
  } catch (err) {
    return {};
  }
}

function markSeen(chatId) {
  const seen = loadSeen();
  seen[chatId] = new Date().toISOString();
  lsSet(LS_SEEN, JSON.stringify(seen));
}

// Ao abrir a página: chat fora de vista cuja última atividade é mais nova que a última olhada fica marcado.
// Sem registro de olhada (1ª vez), conta como visto agora: nada acende sem motivo.
function initUnread(view, visible) {
  if (!view) return;
  const seen = loadSeen();
  const last = Date.parse(seen[view.id] || "");
  if (visible || Number.isNaN(last)) {
    markSeen(view.id);
    return;
  }
  const updated = Date.parse(view.chat.updated || "");
  const msgs = view.chat.messages || [];
  const answered = msgs.length && msgs[msgs.length - 1].role === "assistant";
  if (!view.chat.running && answered && updated > last) view.unread = "done";
}

// Página recarregada com a resposta ainda rodando no servidor: ponto animado + aviso; olha o chat até ela acabar.
function watchServerRun(view) {
  if (view.watchTimer) return;
  view.serverRunning = true;
  startStatusTicker();
  setStatus(view, { phase: "servidor", detail: view.chat.backend, since: view.chat.running_since || Date.now() / 1000 });
  const poll = async () => {
    if (!state.views.has(view.id)) return;
    let data = null;
    try {
      data = await api("GET", "/api/chats/" + view.id);
    } catch (err) {
      data = null;
    }
    if (!state.views.has(view.id)) return;
    if (data && data.running === true) {
      syncApprovals(view, data.pending_approvals);
      for (const ev of data.events || []) if (ev.type === "subagent") renderSubagent(view, ev); // cartões continuam andando
      view.chat.events = data.events || view.chat.events;
    }
    if (data && data.running !== true) {
      view.watchTimer = null;
      view.serverRunning = false;
      view.chat = data;
      clearStatus(view);
      renderMessages(view);
      const n = areaOf(view.id);
      if (n !== null && !isVisible(view)) view.unread = "done";
      else markSeen(view.id);
      renderControls(view);
      renderBackends(view);
      if (n !== null) renderTabs(n);
      return;
    }
    view.watchTimer = setTimeout(poll, 3000);
  };
  view.watchTimer = setTimeout(poll, 3000);
  renderControls(view);
}

// ------------------------------------------------------------------ pedidos de permissão (Story 9.7)
// Em "pode editar pedindo" o servidor para antes de escrever/apagar/mover/rodar comando e manda `approval`.
// A tela mostra um cartão no chat (com o diff ou o comando inteiro) e responde por POST /api/chats/<id>/approval.
// Conteúdo vindo do modelo só entra por textContent (nunca como HTML).

const APPROVAL_KIND_LABEL = { edit: "edições", move: "mover", delete: "apagar", command: "comandos", other: "outras ferramentas" };

function approvalDiffNodes(text) {
  const box = el("pre", { class: "approval-diff" });
  for (const line of String(text).split("\n")) {
    let cls = "ctx";
    if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    box.append(el("span", { class: "dl " + cls, text: line === "" ? " " : line }));
  }
  return box;
}

function setCardState(card, text, cls) {
  card.box.classList.remove("pending", "allowed", "denied", "stopped");
  card.box.classList.add(cls);
  for (const b of card.buttons) b.disabled = true;
  card.state.textContent = text;
}

// Mostra o cartão de um pedido (também os que vêm em `pending_approvals` ao abrir a página).
function renderApprovalCard(view, ev) {
  if (!ev || typeof ev.id !== "string") return;
  if (!view.approvals) view.approvals = new Map();
  if (view.approvals.has(ev.id)) return;
  const answer = async (choice) => {
    for (const b of card.buttons) b.disabled = true;
    try {
      await rawRequest("POST", "/api/chats/" + view.id + "/approval", { id: ev.id, answer: choice });
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        // já respondido, parado ou de outro chat: o cartão não vale mais
        card.box.remove();
        view.approvals.delete(ev.id);
        return;
      }
      for (const b of card.buttons) b.disabled = false;
      addNote(view, "não consegui responder ao pedido: " + (err && err.message ? err.message : err), "error");
      return;
    }
    if (choice === "deny") setCardState(card, "negado", "denied");
    else if (choice === "allow_always") {
      setCardState(card, "permitido (e sempre " + (APPROVAL_KIND_LABEL[ev.kind] || "deste tipo") + " neste chat)", "allowed");
      const list = Array.isArray(view.chat.allow_always) ? view.chat.allow_always.slice() : [];
      if (ev.kind && !list.includes(ev.kind)) list.push(ev.kind);
      view.chat.allow_always = list;
      renderCfgLine(view);
    } else setCardState(card, "permitido", "allowed");
  };
  const allowBtn = el("button", { type: "button", class: "approval-allow", text: "Permitir", onclick: () => answer("allow") });
  const alwaysBtn = el("button", { type: "button", class: "approval-always", text: "Permitir sempre neste chat", title: "Vale para este tipo de ação (" + (APPROVAL_KIND_LABEL[ev.kind] || "deste tipo") + ") até fechar o chat", onclick: () => answer("allow_always") });
  const denyBtn = el("button", { type: "button", class: "approval-deny", text: "Negar", onclick: () => answer("deny") });
  const state = el("span", { class: "approval-state" });
  const body = ev.diff ? approvalDiffNodes(ev.diff) : (ev.detail ? el("pre", { class: "approval-detail", text: String(ev.detail) }) : null);
  const box = el("div", { class: "approval pending", role: "group", "aria-label": String(ev.title || "Pedido de permissão") },
    el("div", { class: "approval-title", text: String(ev.title || ((ev.backend || "a IA") + " quer fazer uma ação")) }),
    ev.target ? el("div", { class: "approval-target", text: String(ev.target) }) : null,
    body,
    el("div", { class: "approval-actions" }, allowBtn, alwaysBtn, denyBtn, state));
  const card = { box, buttons: [allowBtn, alwaysBtn, denyBtn], state };
  view.approvals.set(ev.id, card);
  view.els.messages.append(box);
  view.pinned = true;
  scrollIfPinned(view);
}

// pedidos que ficaram sem resposta quando a resposta acabou ou foi parada
function stopPendingApprovals(view) {
  if (!view.approvals) return;
  for (const card of view.approvals.values()) {
    if (card.box.classList.contains("pending")) setCardState(card, "parado: nada foi feito", "stopped");
  }
}

function syncApprovals(view, list) {
  if (!Array.isArray(list)) return;
  for (const ev of list) renderApprovalCard(view, ev);
}

// ------------------------------------------------------------------ cartões de subagente (Épico 10, decisão 5.7)
// Evento `subagent` do stream = retrato inteiro do cartão (Claude Code: Story 10.3; `delegar` do cockpit: 10.4). A tela troca
// o cartão pelo `id` (os helpers puros estão em subagents.js). Título, passos e resposta vêm do modelo: só entram por textContent.
// Clicar no cabeçalho abre os passos e a resposta. Gravado em `chat.events`: ao reabrir o chat, renderMessages os redesenha.

function subagentBackendLabel(card) {
  return card.backend ? backendLabel(card.backend) : "";
}

function buildSubagentCard(view, id) {
  const dot = el("span", { class: "sub-dot", "aria-hidden": "true" });
  const title = el("span", { class: "sub-title" });
  const stateEl = el("span", { class: "sub-state" });
  const timeEl = el("span", { class: "sub-time" });
  const head = el("button", { type: "button", class: "sub-head", "aria-expanded": "false" }, dot, title, stateEl, timeEl);
  const meta = el("div", { class: "sub-meta" });
  const stepEl = el("div", { class: "sub-step" });
  const stepsEl = el("ol", { class: "sub-steps" });
  const answerEl = el("pre", { class: "sub-answer" });
  const body = el("div", { class: "sub-body", hidden: true },
    el("div", { class: "sub-label", text: "passos" }), stepsEl, el("div", { class: "sub-label", text: "resposta" }), answerEl);
  const box = el("div", { class: "subagent running", role: "group", "data-id": id }, head, meta, stepEl, body);
  const entry = { box, head, title, stateEl, timeEl, meta, stepEl, stepsEl, answerEl, body, data: null, open: false, stepsKey: "" };
  head.addEventListener("click", () => {
    entry.open = !entry.open;
    body.hidden = !entry.open;
    head.setAttribute("aria-expanded", entry.open ? "true" : "false");
    if (entry.open) view.pinned = false;
  });
  return entry;
}

function paintSubagent(entry) {
  const card = entry.data;
  entry.box.className = "subagent " + card.state + (card.parent ? " nested" : "");
  entry.title.textContent = card.title;
  entry.stateEl.textContent = Sub.stateLabel(card.state);
  entry.meta.textContent = Sub.metaLine(card, subagentBackendLabel(card));
  const step = Sub.stepText(card);
  entry.stepEl.textContent = step;
  entry.stepEl.hidden = !step;
  entry.timeEl.textContent = Sub.timeText(card, Date.now() / 1000);
  const rows = Sub.stepRows(card);
  const key = JSON.stringify(rows);
  if (key !== entry.stepsKey) { // a lista só é refeita quando mudou (o cartão aberto não pisca nem perde a rolagem)
    entry.stepsKey = key;
    clear(entry.stepsEl);
    for (const row of rows) {
      entry.stepsEl.append(el("li", { class: row.ok === false ? "bad" : row.ok === true ? "ok" : "" },
        el("span", { class: "sub-mark", text: row.mark }), el("span", { class: "sub-step-label", text: row.label })));
    }
    if (!rows.length) entry.stepsEl.append(el("li", { class: "none", text: "nenhum passo ainda" }));
  }
  entry.answerEl.textContent = Sub.answerText(card);
  entry.box.title = card.reason || "";
}

function renderSubagent(view, ev, before) {
  const prev = view.subagents.get(ev && ev.id);
  const card = Sub.merge(prev ? prev.data : null, ev);
  if (!card) return;
  let entry = prev;
  if (!entry) {
    entry = buildSubagentCard(view, card.id);
    view.subagents.set(card.id, entry);
    // o cartão novo fica ACIMA da resposta que já começou a aparecer: a resposta principal continua embaixo
    if (before && before.parentNode === view.els.messages) view.els.messages.insertBefore(entry.box, before);
    else view.els.messages.append(entry.box);
  }
  entry.data = card;
  paintSubagent(entry);
  if (card.state === "running") startStatusTicker();
  updateSubagentBar(view);
  scrollIfPinned(view);
}

function tickSubagents(view) {
  if (!view.subRunning) return;
  for (const entry of view.subagents.values()) {
    if (entry.data && entry.data.state === "running") entry.timeEl.textContent = Sub.timeText(entry.data, Date.now() / 1000);
  }
}

// topo do chat: "2 subagentes rodando"; a aba acende o ponto animado enquanto algum roda
function updateSubagentBar(view) {
  const n = Sub.runningCount(Array.from(view.subagents.values(), (entry) => entry.data));
  const text = Sub.headline(n);
  const bar = view.els.subBar;
  bar.hidden = !text;
  bar.querySelector(".sub-bar-text").textContent = text;
  if (n !== view.subRunning) {
    view.subRunning = n;
    const area = areaOf(view.id);
    if (area !== null) renderTabs(area);
  }
}

// a resposta acabou ou foi parada: cartão que ainda "roda" na tela não roda mais
function stopRunningSubagents(view, reason) {
  for (const entry of view.subagents.values()) {
    if (entry.data && entry.data.state === "running") {
      entry.data = { ...entry.data, state: "stopped", reason };
      paintSubagent(entry);
    }
  }
  updateSubagentBar(view);
}

// ------------------------------------------------------------------ envio e streaming (SSE em fetch)

async function submitComposer(view) {
  const text = view.els.input.value;
  if (!text.trim() || isBusy(view)) return;
  // "/algo": comando do cockpit roda aqui; cinza ou desconhecido não envia nada; o resto vai ao chat
  let action = { kind: "send" };
  if (window.CockpitCommands.parse(text)) {
    let list = null;
    try {
      list = await commandsFor(view);
    } catch (err) {
      list = null; // sem a lista, não impede de conversar
    }
    if (isBusy(view) || view.els.input.value !== text) return; // mudou durante a espera
    action = window.CockpitCommands.decide(list, text);
  }
  if (action.kind === "blocked") {
    closeSlash(view);
    addNote(view, action.message, "warn");
    return;
  }
  if (action.kind === "local") {
    view.els.input.value = "";
    closeSlash(view);
    autosizeComposer(view);
    await runLocalCommand(view, action.name);
    return;
  }
  sendMessage(view, text);
}

function stopRun(view) {
  if (!view.running || !view.ctl) return;
  view.stopped = true;
  setStatus(view, { phase: "parado", detail: view.liveBackend || view.chat.backend, since: Date.now() / 1000 }); // o aviso mostra "parado" na hora
  view.ctl.abort();
}

function parseSseBlock(block) {
  let name = "";
  const data = [];
  for (const line of block.split("\n")) {
    if (!line || line.startsWith(":")) continue;
    const at = line.indexOf(":");
    const field = at < 0 ? line : line.slice(0, at);
    let value = at < 0 ? "" : line.slice(at + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") name = value;
    else if (field === "data") data.push(value);
  }
  if (!data.length) return null;
  try {
    const parsed = JSON.parse(data.join("\n"));
    if (parsed && typeof parsed === "object") {
      if (!parsed.type && name) parsed.type = name;
      return parsed;
    }
  } catch (err) {
    console.warn("evento SSE ilegível ignorado");
  }
  return null;
}

async function readSse(body, onEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    buffer = buffer.replace(/\r\n/g, "\n");
    let cut = buffer.indexOf("\n\n");
    while (cut >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const ev = parseSseBlock(block);
      if (ev) onEvent(ev);
      cut = buffer.indexOf("\n\n");
    }
  }
  buffer += decoder.decode();
  if (buffer.trim()) {
    const ev = parseSseBlock(buffer.replace(/\r\n/g, "\n"));
    if (ev) onEvent(ev);
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function openStream(view, text, ctl) {
  const attempts = Date.now() - view.lastAbortAt < 6000 ? 5 : 1;
  for (let i = 1; ; i += 1) {
    const resp = await fetch("/api/chats/" + view.id + "/messages", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }), signal: ctl.signal, cache: "no-store",
    });
    if (resp.ok) return resp;
    let data = null;
    try {
      data = await resp.json();
    } catch (err) {
      data = null;
    }
    const message = data && typeof data.error === "string" ? data.error : "erro " + resp.status;
    // 409 "precisa de uma pasta" é recusa definitiva; os outros 409 são "chat ocupado" e valem nova tentativa
    const needsDir = resp.status === 409 && NEEDS_DIR_RE.test(message);
    if (resp.status === 409 && !needsDir && i < attempts) {
      await sleep(700);
      continue;
    }
    throw new ApiError(resp.status, resp.status === 409 && !needsDir
      ? "chat ocupado: a resposta anterior ainda está terminando; tente de novo em instantes" : message, data);
  }
}

async function sendMessage(view, text) {
  if (runningCount() + (ui.picking ? 1 : 0) >= MAX_STREAMS) {
    notice("O navegador só aguenta " + MAX_STREAMS + " respostas ao mesmo tempo (limite de 6 conexões por site, 1 fica livre). Espere uma terminar.", "error");
    return;
  }
  const ctl = new AbortController();
  view.ctl = ctl;
  view.running = true;
  view.stopped = false;
  view.stream = { bubble: null, acc: "", terminal: null };
  view.editedFiles = new Set();
  setStatus(view, { phase: "enviando", detail: view.chat.backend, since: Date.now() / 1000 });
  view.els.banner.hidden = true;
  const typed = text;
  view.els.input.value = "";
  closeSlash(view);
  autosizeComposer(view);
  renderControls(view);
  renderTabs(areaOf(view.id));
  let outcome = "done";
  let sent = false;
  let needsDir = false;
  try {
    const resp = await openStream(view, text, ctl);
    sent = true;
    addMessage(view, "user", typed, "");
    placeStatus(view);
    view.pinned = true;
    scrollIfPinned(view);
    await readSse(resp.body, (ev) => handleEvent(view, ev));
    if (!view.stream.terminal) {
      outcome = "error";
      addNote(view, "a conexão terminou antes do fim da resposta", "error");
    } else {
      outcome = view.stream.terminal;
    }
  } catch (err) {
    if (err && err.name === "AbortError") {
      outcome = "stopped";
      view.lastAbortAt = Date.now();
      if (!view.closing) markStopped(view);
    } else {
      outcome = "error";
      if (!sent && !view.els.input.value) {
        view.els.input.value = typed;
        autosizeComposer(view);
      }
      addNote(view, err instanceof ApiError ? err.message : "conexão perdida durante a resposta", "error");
      needsDir = err instanceof ApiError && err.status === 409 && NEEDS_DIR_RE.test(err.message);
    }
  }
  await finishRun(view, outcome);
  if (needsDir && state.views.get(view.id) === view) await askForFolder(view);
}

function markStopped(view) {
  const s = view.stream;
  if (s && s.bubble) {
    s.bubble.box.classList.add("partial");
    s.bubble.box.insertBefore(el("div", { class: "meta", text: "interrompido: texto parcial, não gravado" }), s.bubble.body);
    s.bubble = null;
  }
  addNote(view, "interrompido por você", "info");
}

async function finishRun(view, outcome) {
  view.running = false;
  view.ctl = null;
  view.stream = null;
  stopPendingApprovals(view);
  stopRunningSubagents(view, outcome === "stopped" ? "parado por você" : "a resposta terminou");
  if (outcome === "stopped" && view.status && view.status.phase === "parado" && !view.closing) {
    // o aviso mostra "parado" por uns instantes antes de sair (a menos que uma resposta nova já tenha começado)
    placeStatus(view);
    setTimeout(() => { if (!view.running && view.status && view.status.phase === "parado") clearStatus(view); }, STOPPED_SHOW_MS);
  } else {
    clearStatus(view);
  }
  if (view.closing) return;
  const n = areaOf(view.id);
  if (n !== null && !isVisible(view) && (outcome === "done" || outcome === "error")) view.unread = outcome;
  else markSeen(view.id);
  renderControls(view);
  if (n !== null) renderTabs(n);
  try {
    view.chat = await api("GET", "/api/chats/" + view.id);
  } catch (err) {
    /* a tela ja tem a resposta; o proximo GET repara o resto */
  }
  view.liveBackend = null;
  renderBackends(view);
  if (areaOf(view.id) !== null) renderTabs(areaOf(view.id));
  if (view.chat.project_dir && ed.root && normPath(view.chat.project_dir) === normPath(ed.root)) await refreshTree();
  await refreshStatus();
  await checkFilesAfterRun(view);
}

function handleEvent(view, ev) {
  const s = view.stream;
  switch (ev.type) {
    case "status":
      setStatus(view, ev);
      break;
    case "approval":
      renderApprovalCard(view, ev);
      break;
    case "subagent":
      renderSubagent(view, ev, s.bubble ? s.bubble.box : null);
      break;
    case "delta": {
      hideStatus(view); // o texto chegou: o aviso de espera sai
      if (!s.bubble) s.bubble = addMessage(view, "assistant", "", "");
      s.acc += ev.text || "";
      s.bubble.body.textContent = s.acc;
      scrollIfPinned(view);
      break;
    }
    case "tool":
      handleTool(view, ev);
      break;
    case "reset":
      if (s.bubble) {
        s.bubble.box.remove();
        s.bubble = null;
      }
      s.acc = "";
      addNote(view, "texto parcial descartado (a resposta recomeça em outro backend)", "info");
      break;
    case "fallback":
      view.liveBackend = ev.to;
      view.liveModel = ev.model || null;
      view.els.bannerText.textContent = "trocou de " + ev.from + " para " + ev.to + " — " + (ev.reason || "sem motivo") + " — " + hhmmNow()
        + fallbackTierText(view, ev);
      view.els.banner.hidden = false;
      renderBackends(view);
      break;
    case "notice": // aviso do servidor (ex.: skill injetada como texto em backend que não é o Claude Code)
      if (typeof ev.text === "string" && ev.text) {
        addNote(view, ev.text, "warn");
        if (ev.kind === "no_tools") {
          // faixa amarela antes da resposta (a mesma da troca de backend): este modelo não edita arquivos
          view.els.bannerText.textContent = ev.text;
          view.els.banner.hidden = false;
        }
      }
      break;
    case "handoff":
      addNote(view, "contexto passado de " + ev.from + " para " + ev.to + " (" + ev.chars + " caracteres via " + ev.via + ")", "info");
      break;
    case "memory": {
      view.mem = { state: ev.state, label: ev.label || "", project: ev.project || "", chars: ev.chars || 0, reason: ev.reason || "" };
      renderMemory(view);
      break;
    }
    case "done": {
      view.liveModel = ev.model || null; // a linha mostra o modelo que RESPONDEU, não o pedido
      if (!s.bubble) s.bubble = addMessage(view, "assistant", "", "");
      s.bubble.body.textContent = ev.text || s.acc;
      const meta = [ev.backend, ev.model].filter(Boolean).join(" · ");
      const usage = ev.usage && typeof ev.usage === "object" ? ev.usage : null;
      const tokens = usage && (usage.input_tokens || usage.output_tokens)
        ? (usage.input_tokens || 0) + " entrada / " + (usage.output_tokens || 0) + " saída tokens" : "";
      const total = typeof ev.elapsed_ms === "number" ? fmtElapsed(ev.elapsed_ms) : "";
      const metaText = [meta, tokens, total].filter(Boolean).join(" · ");
      if (metaText) s.bubble.box.insertBefore(el("div", { class: "meta", text: metaText }), s.bubble.body);
      if (ev.switched) {
        view.liveBackend = ev.backend;
        view.chat.backend = ev.backend;
      }
      s.terminal = "done";
      scrollIfPinned(view);
      break;
    }
    case "error":
      addNote(view, "erro: " + (ev.message || "sem detalhe") + (typeof ev.elapsed_ms === "number" ? " (" + fmtElapsed(ev.elapsed_ms) + ")" : ""), "error");
      s.terminal = "error";
      break;
    default:
      break;
  }
  placeStatus(view);
}

function handleTool(view, ev) {
  const name = String(ev.name || "ferramenta");
  const file = typeof ev.file === "string" && ev.file ? ev.file : "";
  const detail = typeof ev.detail === "string" && ev.detail ? ev.detail : "";
  const dir = view.chat.project_dir || "";
  const rel = file ? relativeTo(dir, file) : "";
  // pedido recusado (trava, argumento ruim, "só ler"): nunca aparece como feito
  if (/^recusado:/i.test(detail)) {
    addNote(view, "recusado — " + name + ": " + detail.replace(/^recusado:\s*/i, ""), "error");
    return;
  }
  if (file && !EDIT_TOOL_RE.test(name)) scheduleTreeRefresh(view);
  if (EDIT_TOOL_RE.test(name) && file) {
    addNote(view, "editou " + rel + (detail && name === "file_change" ? " (" + detail + ")" : ""), "edit");
    const key = absKey(dir, file);
    view.editedFiles.add(key);
    scheduleTreeRefresh(view);
    setTimeout(() => checkOpenFiles((f) => f.key === key, { noteDirty: true }), 1500);
    return;
  }
  if (name === "command") {
    addNote(view, "executou" + (detail ? ": " + detail : " um comando"), "info");
    return;
  }
  if ((name === "Move" || name === "Delete") && file) {
    const key = absKey(dir, file);
    addNote(view, name === "Move" ? "moveu " + rel + " → " + detail.replace(/^para\s+/i, "") : "mandou " + rel + " para a Lixeira", "edit");
    view.editedFiles.add(key);
    setTimeout(() => checkOpenFiles((f) => f.key === key, { noteDirty: true }), 1500);
    return;
  }
  if (name === "LS") {
    addNote(view, "listou " + (!rel || normPath(file) === normPath(dir) ? "a pasta do projeto" : rel), "info");
    return;
  }
  if (name === "Grep" && detail) {
    addNote(view, "buscou “" + detail + "”", "info");
    return;
  }
  if (name === "Read" && rel) {
    addNote(view, "leu " + rel, "info");
    return;
  }
  addNote(view, "usou " + name + (file ? " " + rel : "") + (detail ? " — " + detail : ""), "info");
}

async function checkFilesAfterRun(view) {
  const dir = view.chat.project_dir ? normPath(view.chat.project_dir) : "";
  const edits = view.editedFiles;
  const editing = canEdit(view.chat);
  await checkOpenFiles((f) => edits.has(f.key) || (editing && dir && f.key.startsWith(dir + "/")), { noteDirty: true });
}

// ------------------------------------------------------------------ "+": chat novo ou salvo

function closePopup() {
  if (ui.popupAway) {
    document.removeEventListener("pointerdown", ui.popupAway, true);
    ui.popupAway = null;
  }
  if (ui.popup) {
    ui.popup.remove();
    ui.popup = null;
  }
}

function pickDefaultBackend() {
  const ids = orderedBackendIds();
  const usable = ids.filter((id) => {
    const cfg = state.config.backends[id] || {};
    const entry = state.statusById[id];
    return cfg.enabled !== false && !cfg.paid && (!entry || entry.state === "ok");
  });
  return usable.find((id) => (state.config.backends[id] || {}).kind === "http") || usable[0] || ids[0];
}

function capReached() {
  if (openCount() < state.maxOpen) return false;
  notice("Teto de " + state.maxOpen + " chats abertos. Feche uma aba para abrir outro (o teto muda na Engrenagem).", "error");
  return true;
}

// Menu "abrir antigo…": só a lista de chats salvos (a criação de chat novo não passa por aqui).
function openOldPopup(n, anchor) {
  closePopup();
  closeCfg();
  closeQuota();
  const area = ui.areas[n];
  const savedBox = el("div", { class: "saved-list" }, el("div", { class: "hint", text: "carregando..." }));
  const popup = el("div", { class: "popup", role: "dialog", "aria-label": "Abrir chat antigo" },
    el("h3", { text: "Chats salvos" }), savedBox);
  area.root.append(popup);
  ui.popup = popup;
  loadSavedList(n, savedBox);
  ui.popupAway = (ev) => {
    if (!popup.contains(ev.target) && ev.target !== anchor) closePopup();
  };
  document.addEventListener("pointerdown", ui.popupAway, true);
  popup.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closePopup(); });
}

async function loadSavedList(n, box) {
  let list;
  try {
    list = (await api("GET", "/api/chats")).chats || [];
  } catch (err) {
    clear(box);
    box.append(el("div", { class: "error", text: "Não consegui listar: " + err.message }));
    return;
  }
  if (!box.isConnected) return;
  clear(box);
  const free = list.filter((c) => !state.views.has(c.id));
  if (!free.length) {
    box.append(el("div", { class: "hint", text: "Nenhum chat salvo fora das abas." }));
    return;
  }
  for (const c of free.slice(0, SAVED_LIST_MAX)) {
    box.append(el("div", { class: "saved-row" },
      el("button", {
        type: "button", class: "open-saved", title: c.title + " · " + c.backend + " · " + c.n_messages + " mensagens",
        text: c.title + " · " + c.backend + " · " + shortDate(c.updated),
        onclick: () => openSavedChat(n, c.id),
      }),
      el("button", { type: "button", text: "apagar", onclick: async () => { await deleteChat(c.id); loadSavedList(n, box); } })));
  }
  if (free.length > SAVED_LIST_MAX) box.append(el("div", { class: "hint", text: "mostrando " + SAVED_LIST_MAX + " de " + free.length }));
}

// Chat em foco para herdar: o último clicado/escrito; sem ele, o ativo da área; sem ele, o 1º ativo que houver.
function inheritSource(n) {
  if (state.focusedView && state.views.has(state.focusedView.id)) return state.focusedView;
  const own = state.views.get(state.areas[n].active);
  if (own) return own;
  for (const m of AREA_NUMBERS) {
    const v = state.views.get(state.areas[m].active);
    if (v) return v;
  }
  return null;
}

// "Novo chat": abre direto, sem pedir backend nem modelo. Herda backend e pasta do chat em foco
// e o modo (só ler / pedindo / sem pedir) e o nível do modelo, sempre com "pago" desligado. Backend pago ou desligado não é herdado.
async function newChat(n) {
  if (capReached()) return;
  closePopup();
  const src = inheritSource(n);
  let backendId = src ? src.chat.backend : "";
  const srcCfg = (state.config.backends || {})[backendId];
  if (!srcCfg || srcCfg.enabled === false || srcCfg.paid) backendId = pickDefaultBackend();
  const srcMode = src && ["read", "ask", "edit"].includes(src.chat.mode) ? src.chat.mode : "read";
  const body = { backend: backendId, pane: n, paid: false, mode: srcMode };
  if (src && Models.TIERS.includes(src.chat.tier)) body.tier = src.chat.tier; // o nível também é herdado (chat antigo sem nível = padrão do ⚙)
  if (src && typeof src.chat.effort === "string" && src.chat.effort) body.effort = src.chat.effort;
  const dir = (src && src.chat.project_dir) || state.lastPicked;
  if (dir) body.project_dir = dir;
  try {
    const chat = await api("POST", "/api/chats", body);
    return mountChat(chat, n);
  } catch (err) {
    notice("Não consegui criar o chat: " + err.message, "error");
    return null;
  }
}

async function openSavedChat(n, id) {
  if (capReached()) return;
  closePopup();
  try {
    await api("PATCH", "/api/chats/" + id, { pane: n });
    const chat = await api("GET", "/api/chats/" + id);
    mountChat(chat, n);
  } catch (err) {
    notice("Não consegui abrir o chat: " + err.message, "error");
  }
}

function mountChat(chat, n, opts) {
  const view = createView(chat);
  const area = state.areas[n];
  area.tabs.push(chat.id);
  if (!opts || opts.activate !== false) area.active = chat.id;
  renderAllTabs();
  saveLayout();
  if (!opts || opts.activate !== false) {
    view.els.input.focus();
    focusView(view);
  }
  return view;
}

// ------------------------------------------------------------------ editor de arquivos (4a área)

const Tabs = window.CockpitTabs;
const FILE_DRAG_TYPE = "application/x-cockpit-filetab";

const ed = {
  root: "", follow: true, gen: 0, expanded: new Set(), files: [],
  groups: [Tabs.createGroup()], panes: [], focusedGroup: 0, // até 2 grupos de abas lado a lado ("Abrir ao lado"); 1 grupo = 1 painel
  touchedRoots: new Set(), tabStore: null, fe: {}, split: null,
  sel: null, clip: null, compareSel: null, specialSeq: 0,
  dirUl: new Map(), shown: new Map(), refreshing: false, refreshAgain: false, refreshTimer: null,
};
// `ed.els` = as peças do painel do grupo em foco. Quem mexe num grupo que não está em foco usa withGroup/inFile.
Object.defineProperty(ed, "els", { get() { return ed.panes[ed.focusedGroup].els; } });

function curGroup() {
  return ed.groups[ed.focusedGroup];
}

function groupIndexOf(key) {
  const at = ed.groups.findIndex((g) => g.tabs.includes(key));
  return at < 0 ? ed.focusedGroup : at;
}

function groupOf(key) {
  return ed.groups[groupIndexOf(key)];
}

function withGroup(index, fn) {
  const keep = ed.focusedGroup;
  ed.focusedGroup = Math.max(0, Math.min(index, ed.groups.length - 1));
  try {
    return fn();
  } finally {
    ed.focusedGroup = Math.max(0, Math.min(keep, ed.groups.length - 1));
  }
}

function inFile(f, fn) {
  return withGroup(groupIndexOf(f.key), fn);
}

function fileByKey(key) {
  return ed.files.find((f) => f.key === key) || null;
}

function isActive(f) {
  return groupOf(f.key).active === f.key;
}

function markFocusedPane() {
  ed.panes.forEach((p, i) => p.root.classList.toggle("focused", ed.panes.length > 1 && i === ed.focusedGroup));
}

// Largura da coluna de arquivos: arrastar a borda esquerda (ou setas); fica no navegador.
function loadFilesWidth() {
  const n = Number(lsGet(LS_FILES_W));
  return Number.isFinite(n) && n >= FILES_W_MIN ? n : FILES_W_DEFAULT;
}

function showPathEnd() {
  const input = ed.fe.rootInput;
  if (input && document.activeElement !== input) input.scrollLeft = input.scrollWidth; // cortado no início, o fim do caminho à vista
}

function setupFilesResizer(handle) {
  let width = loadFilesWidth();
  const apply = (w, save) => {
    const room = ui.grid.clientWidth > 0 ? ui.grid.clientWidth - CENTER_W_MIN : Infinity;
    width = Math.max(FILES_W_MIN, Math.min(w, Math.max(FILES_W_MIN, room)));
    ui.grid.style.setProperty("--files-w", width + "px");
    handle.setAttribute("aria-valuenow", String(Math.round(width)));
    if (save) lsSet(LS_FILES_W, String(Math.round(width)));
    showPathEnd();
  };
  apply(width, false);
  handle.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    handle.setPointerCapture(ev.pointerId);
    handle.classList.add("dragging");
    const startX = ev.clientX;
    const startW = width;
    const move = (e) => apply(startW - (e.clientX - startX), false); // arrastar para a esquerda alarga a coluna
    const stop = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", stop);
      handle.removeEventListener("pointercancel", stop);
      handle.classList.remove("dragging");
      apply(width, true);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", stop);
    handle.addEventListener("pointercancel", stop);
  });
  handle.addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
    ev.preventDefault();
    apply(width + (ev.key === "ArrowLeft" ? 16 : -16), true);
  });
  window.addEventListener("resize", () => apply(width, false));
}

// Coluna da direita, de cima a baixo: botões no topo, caminho da pasta e a árvore.
function buildFilesArea() {
  const rootInput = el("input", {
    type: "text", class: "root", list: "recent-dirs", spellcheck: false,
    placeholder: "pasta do projeto", "aria-label": "Pasta do projeto do editor",
  });
  const followBox = el("input", { type: "checkbox", checked: true, "aria-label": "Seguir a pasta do painel em foco" });
  const followLabel = el("label", { title: "Usa a pasta do chat que você clicou por último" }, followBox, "seguir o painel");
  const refreshBtn = el("button", { type: "button", text: "atualizar", title: "Recarrega a árvore" });
  const cursorBtn = el("button", { type: "button", text: "abrir no Cursor", title: "Abre o arquivo (ou a pasta) no Cursor / VS Code" });
  // Topo: cota, memória, contador de chats e engrenagem.
  const quotaBtn = el("button", {
    type: "button", id: "quota-btn", class: "quota-btn", "aria-haspopup": "dialog", "aria-expanded": "false",
    "aria-label": "Cota e saldo de cada IA", title: "Cota e saldo de cada IA", onclick: toggleQuota,
  }, el("span", { "aria-hidden": "true", text: "◔" }), " cota");
  const memoryBox = el("span", { id: "memory-global", class: "top-memory", title: "Estado do ai-memory", text: "memória: ?" });
  const countBox = el("span", { id: "open-count", class: "top-count", title: "Chats abertos", text: "chats 0/5" });
  const settingsBtn = el("button", {
    type: "button", id: "open-settings", class: "top-gear", "aria-label": "Engrenagem",
    title: "Engrenagem: ordem do fallback, ligar/desligar, tetos locais", onclick: openSettings, text: "⚙",
  });
  const filesTop = el("div", { class: "files-top", role: "toolbar", "aria-label": "Cota, memória, chats e engrenagem" },
    quotaBtn, memoryBox, el("span", { class: "spacer" }), countBox, settingsBtn);
  ui.quotaBtn = quotaBtn;
  ui.memoryBox = memoryBox;
  ui.countBox = countBox;
  const pickBtn = makePickButton(async () => {
    const path = await pickFolder();
    if (!path) return;
    ed.follow = false;
    followBox.checked = false;
    rootInput.value = path;
    setEditorRoot(path, { typed: true });
  });
  const actions = el("div", { class: "files-actions", role: "toolbar", "aria-label": "Pasta e arquivos" }, pickBtn, refreshBtn, followLabel, cursorBtn);
  const pathRow = el("div", { class: "files-path" }, rootInput);
  const tree = el("div", { class: "tree", role: "tree", "aria-label": "Árvore de arquivos" });
  const resizer = el("div", {
    class: "files-resizer", role: "separator", "aria-orientation": "vertical", tabindex: "0",
    "aria-label": "Largura da coluna de arquivos (arraste ou use as setas)", title: "Arraste para mudar a largura da coluna",
  });
  const root = el("section", { class: "area files-area", "aria-label": "Arquivos" }, resizer, filesTop, actions, pathRow, tree);
  setupFilesResizer(resizer);
  ed.fe = { rootInput, followBox, tree, cursorBtn };
  tree.tabIndex = 0;
  tree.addEventListener("keydown", treeKeys);
  tree.addEventListener("contextmenu", (ev) => { // espaço vazio da árvore = menu da pasta raiz
    if (!ed.root) return;
    ev.preventDefault();
    openTreeMenu(ev.clientX, ev.clientY, { rel: "", kind: "root" });
  });

  rootInput.addEventListener("change", () => {
    ed.follow = false;
    followBox.checked = false;
    setEditorRoot(rootInput.value.trim(), { typed: true });
  });
  rootInput.addEventListener("blur", showPathEnd);
  followBox.addEventListener("change", () => {
    ed.follow = followBox.checked;
    saveLayout();
    if (ed.follow && state.focusedView && state.focusedView.chat.project_dir) {
      setEditorRoot(state.focusedView.chat.project_dir, { fromFollow: true });
    }
  });
  refreshBtn.addEventListener("click", () => buildTree());
  cursorBtn.addEventListener("click", () => openInEditor());
  return root;
}

// Leitor (canto de cima, à direita dos chats): 1 ou 2 painéis (grupos de abas) lado a lado.
function buildReaderArea() {
  const split = el("div", { class: "reader-split" });
  const root = el("section", { class: "area reader-area", "aria-label": "Leitor de arquivos" }, split);
  ed.split = split;
  const pane = buildPane();
  ed.panes.push(pane);
  split.append(pane.root);
  return root;
}

// Um painel: barra de abas do grupo + o arquivo da aba ativa.
function buildPane() {
  const fileTabs = el("div", { class: "file-tabs", role: "tablist", "aria-label": "Arquivos abertos" });
  const note = el("div", { class: "file-note", hidden: true });
  const conflict = el("div", { class: "conflict", role: "alert", hidden: true });
  const placeholder = el("div", { class: "placeholder", text: "Abra um arquivo pela árvore." });
  const text = el("textarea", { class: "editor-text", spellcheck: false, "aria-label": "Conteúdo do arquivo", wrap: "off" });
  // Código colorido e editável sem editor rico: um <pre> espelho (com as cores) atrás de um textarea de
  // texto transparente, mesma fonte/margens, rolagem sincronizada. Arquivo só-leitura, grande ou de
  // extensão sem linguagem usa o textarea puro (classe "plain").
  const mirrorCode = el("code", { class: "hljs" });
  const mirror = el("pre", { class: "code-mirror", "aria-hidden": "true" }, mirrorCode);
  const wrap = el("div", { class: "code-wrap plain", hidden: true }, mirror, text);
  const preview = el("div", { class: "md-preview", hidden: true, tabindex: "0", role: "document", "aria-label": "Preview do markdown" });
  const special = el("div", { class: "special-view", hidden: true });
  const codeBtn = el("button", { type: "button", text: "código", "aria-pressed": "true", title: "Ver e editar o texto" });
  const previewBtn = el("button", { type: "button", text: "preview", "aria-pressed": "false", title: "Ver o markdown renderizado (sanitizado)" });
  const mdToggle = el("span", { class: "mode-sw md-toggle", role: "group", "aria-label": "Modo do arquivo markdown", hidden: true }, codeBtn, previewBtn);
  const status = el("span", { class: "status-text" });
  const saveBtn = el("button", { type: "button", text: "Salvar", disabled: true, title: "Ctrl+S" });
  const reloadBtn = el("button", { type: "button", text: "Recarregar do disco", disabled: true });
  const statusBar = el("div", { class: "editor-status" }, status, el("span", { class: "spacer" }), mdToggle, reloadBtn, saveBtn);
  const box = el("div", { class: "editor-box" }, note, conflict, placeholder, wrap, preview, special, statusBar);
  const root = el("div", { class: "pane" }, fileTabs, box);
  const els = { fileTabs, note, conflict, placeholder, text, wrap, mirror, mirrorCode, preview, special, mdToggle, codeBtn, previewBtn, status, saveBtn, reloadBtn };
  const pane = { root, els };
  const index = () => ed.panes.indexOf(pane);
  // o painel onde o dono mexeu vira o grupo em foco
  const focusMe = () => {
    const i = index();
    if (i >= 0 && ed.focusedGroup !== i) {
      ed.focusedGroup = i;
      markFocusedPane();
    }
  };
  root.addEventListener("focusin", focusMe);
  root.addEventListener("pointerdown", focusMe, true);

  // roda do mouse na barra de abas rola na horizontal
  fileTabs.addEventListener("wheel", (ev) => {
    if (fileTabs.scrollWidth <= fileTabs.clientWidth || Math.abs(ev.deltaX) > Math.abs(ev.deltaY)) return;
    ev.preventDefault();
    fileTabs.scrollLeft += ev.deltaY;
  }, { passive: false });
  // soltar uma aba no espaço vazio da barra = vai para o fim deste grupo
  fileTabs.addEventListener("dragover", (ev) => {
    if (ev.dataTransfer && Array.from(ev.dataTransfer.types).includes(FILE_DRAG_TYPE)) {
      ev.preventDefault();
      ev.dataTransfer.dropEffect = "move";
    }
  });
  fileTabs.addEventListener("drop", (ev) => {
    if (!ev.dataTransfer || ev.defaultPrevented) return;
    const key = ev.dataTransfer.getData(FILE_DRAG_TYPE);
    if (!key) return;
    ev.preventDefault();
    moveFileTab(key, Infinity, index());
  });
  text.addEventListener("input", () => {
    focusMe();
    const f = activeFile();
    if (f && !f.readonly) {
      f.draft = text.value;
      const before = f.hlSkipped;
      if (text.value.length <= HL_SYNC_CHARS) paintMirror(f);
      else scheduleMirror();
      if (before !== f.hlSkipped) renderFileNotes(f);
      renderFileTabs(false);
      renderEditorStatus();
    }
  });
  text.addEventListener("scroll", () => syncMirror(els));
  text.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      saveActive(false);
    }
  });
  codeBtn.addEventListener("click", () => setFileView(activeFile(), "code"));
  previewBtn.addEventListener("click", () => setFileView(activeFile(), "preview"));
  preview.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      saveActive(false);
    }
  });
  // links do preview: só http/https/mailto têm href (ver o gancho do DOMPurify); nada navega a janela do cockpit
  preview.addEventListener("click", (ev) => {
    const a = ev.target instanceof Element ? ev.target.closest("a") : null;
    if (a && (!a.getAttribute("href") || a.getAttribute("target") !== "_blank")) ev.preventDefault();
  });
  saveBtn.addEventListener("click", () => saveActive(false));
  reloadBtn.addEventListener("click", () => {
    const f = activeFile();
    if (f) reloadFile(f, true);
  });
  return pane;
}

// 2º grupo ao lado do 1º (no máximo 2). Devolve o índice do novo grupo.
function addGroup() {
  ed.groups.push(Tabs.createGroup());
  const pane = buildPane();
  ed.panes.push(pane);
  ed.split.append(pane.root);
  markFocusedPane();
  return ed.groups.length - 1;
}

// Grupo vazio some (volta a 1 painel); o 1º painel nunca some.
function collapseEmptyGroups() {
  for (let i = ed.groups.length - 1; i >= 0; i -= 1) {
    if (ed.groups.length > 1 && ed.groups[i].tabs.length === 0) {
      ed.groups.splice(i, 1);
      ed.panes[i].root.remove();
      ed.panes.splice(i, 1);
    }
  }
  ed.focusedGroup = Math.max(0, Math.min(ed.focusedGroup, ed.groups.length - 1));
  markFocusedPane();
}

// ---- diálogo de confirmação dentro da página (nunca a caixa de confirmação do navegador)

// buttons: [{ id, label }]; o primeiro recebe o foco. Esc (ou outro diálogo abrindo) = `cancel`. Devolve o id escolhido.
function askChoice(opts) {
  if (ui.confirmDlg) ui.confirmDlg.finish(ui.confirmDlg.cancel);
  return new Promise((resolve) => {
    const dlg = el("dialog", { class: "confirm-dlg", "aria-labelledby": "confirm-title" });
    const finish = (id) => {
      if (ui.confirmDlg && ui.confirmDlg.dlg === dlg) ui.confirmDlg = null;
      try {
        dlg.close();
      } catch (err) {
        /* já fechado */
      }
      dlg.remove();
      resolve(id);
    };
    const buttons = opts.buttons.map((b) => el("button", { type: "button", text: b.label, onclick: () => finish(b.id) }));
    dlg.append(
      el("h2", { id: "confirm-title", text: opts.title }),
      el("p", { class: "confirm-msg", text: opts.message }),
      el("div", { class: "dialog-actions" }, ...buttons));
    dlg.addEventListener("cancel", (ev) => {
      ev.preventDefault();
      finish(opts.cancel);
    });
    ui.confirmDlg = { dlg, finish, cancel: opts.cancel };
    document.body.append(dlg);
    dlg.showModal();
  });
}

// texto curto numa caixa dentro da página (nome de arquivo, texto a procurar). Devolve o texto ou null (Esc/Cancelar).
function askText(opts) {
  if (ui.confirmDlg) ui.confirmDlg.finish(ui.confirmDlg.cancel);
  return new Promise((resolve) => {
    const dlg = el("dialog", { class: "confirm-dlg", "aria-labelledby": "confirm-title" });
    const input = el("input", { type: "text", class: "ask-input", value: opts.value || "", spellcheck: false, "aria-label": opts.label });
    const finish = (value) => {
      if (ui.confirmDlg && ui.confirmDlg.dlg === dlg) ui.confirmDlg = null;
      try {
        dlg.close();
      } catch (err) {
        /* já fechado */
      }
      dlg.remove();
      resolve(value);
    };
    const ok = () => {
      const v = input.value.trim();
      if (v) finish(v);
    };
    dlg.append(
      el("h2", { id: "confirm-title", text: opts.title }),
      el("label", { class: "confirm-msg" }, opts.label, el("br"), input),
      el("div", { class: "dialog-actions" },
        el("button", { type: "button", text: opts.ok || "OK", onclick: ok }),
        el("button", { type: "button", text: "Cancelar", onclick: () => finish(null) })));
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        ok();
      }
    });
    dlg.addEventListener("cancel", (ev) => {
      ev.preventDefault();
      finish(null);
    });
    ui.confirmDlg = { dlg, finish: () => finish(null), cancel: null };
    document.body.append(dlg);
    dlg.showModal();
    input.focus();
    input.select();
  });
}

// ---- grupo de abas de arquivo (estado puro em web/tabs.js)

function activeFile() {
  const key = curGroup().active;
  return key ? fileByKey(key) : null;
}

function isDirty(f) {
  return !f.kind && !f.readonly && f.draft !== f.base;
}

function saveTabs() {
  if (!ed.tabStore) ed.tabStore = Tabs.parseStore(lsGet(LS_FILE_TABS));
  const byRoot = new Map();
  for (const g of ed.groups) {
    for (const key of g.tabs) {
      const f = fileByKey(key);
      if (!f || f.kind) continue; // abas de comparar/referências/histórico não voltam depois
      const rk = normPath(f.root);
      if (!byRoot.has(rk)) byRoot.set(rk, { root: f.root, files: [] });
      byRoot.get(rk).files.push(f);
    }
  }
  const act = curGroup().active;
  for (const rk of new Set([...ed.touchedRoots, ...byRoot.keys()])) {
    const hit = byRoot.get(rk);
    const prev = ed.tabStore.roots[rk];
    const entry = hit ? Tabs.makeEntry(hit.root, hit.files, act, prev ? prev.active : null) : null;
    Tabs.setEntry(ed.tabStore, rk, entry);
  }
  lsSet(LS_FILE_TABS, JSON.stringify(ed.tabStore));
}

function newFileRecord(root, rel, view) {
  return {
    key: absKey(root, rel), root, path: rel, name: rel.split("/").pop(), cursor: 0, scroll: 0, previewScroll: 0,
    view: view || "code", loaded: false, missing: false, loadError: "", binary: false, readonly: false, reason: "",
    truncated: false, eol: "\n", base: "", draft: "", diskNote: false, conflict: null,
  };
}

// Abas guardadas da pasta voltam como abas "ainda não lidas": o conteúdo só vem do disco quando a aba é aberta.
function restoreTabsForRoot(root) {
  const rk = normPath(root);
  if (!rk || ed.touchedRoots.has(rk)) return;
  ed.touchedRoots.add(rk);
  if (!ed.tabStore) ed.tabStore = Tabs.parseStore(lsGet(LS_FILE_TABS));
  const entry = ed.tabStore.roots[rk];
  if (!entry) return;
  const g = curGroup();
  const before = g.active;
  for (const t of entry.tabs) {
    const key = absKey(root, t.path);
    if (fileByKey(key)) continue;
    ed.files.push(newFileRecord(root, t.path, t.view));
    Tabs.open(g, key);
  }
  g.active = before || absKey(root, entry.active);
  if (!fileByKey(g.active)) g.active = g.tabs[0] || null;
  saveTabs();
  const f = activeFile();
  if (f && !f.loaded) activateFile(f);
  else renderFileTabs(true);
}

// ---- abas: desenhar, trocar, fechar, reordenar (em 1 ou 2 grupos)

// Tira a aba do grupo de origem e a põe no grupo `dst` (na posição `at`, se vier). `keepEmpty`: o grupo de
// origem fica mesmo vazio ("Abrir ao lado" com 1 só arquivo aberto).
function relocateTab(f, dst, at, keepEmpty) {
  const from = groupIndexOf(f.key);
  withGroup(from, stashActive);
  Tabs.close(ed.groups[from], f.key);
  const target = ed.groups[dst];
  Tabs.open(target, f.key);
  if (at !== undefined) Tabs.move(target, f.key, at);
  if (!keepEmpty) collapseEmptyGroups();
  ed.focusedGroup = groupIndexOf(f.key);
  markFocusedPane();
  ed.groups.forEach((g, i) => {
    const a = g.active ? fileByKey(g.active) : null;
    showFile(a, i);
  });
  saveTabs();
}

function moveFileTab(key, to, targetGroup) {
  const from = groupIndexOf(key);
  const dst = targetGroup === undefined ? from : targetGroup;
  if (dst === from) {
    if (Tabs.move(ed.groups[from], key, to)) {
      renderFileTabs(true);
      saveTabs();
    }
    return;
  }
  const f = fileByKey(key);
  if (f && dst >= 0 && dst < ed.groups.length) relocateTab(f, dst, to, false);
}

function renderFileTabs(ensureVisible) {
  ed.groups.forEach((g, i) => withGroup(i, () => renderGroupTabs(g, i, ensureVisible)));
}

function renderGroupTabs(g, gi, ensureVisible) {
  const e = ed.els;
  const bar = e.fileTabs;
  const keepScroll = bar.scrollLeft;
  clear(bar);
  const items = g.tabs.map(fileByKey).filter(Boolean);
  const names = Tabs.labels(items.filter((f) => !f.kind).map((f) => ({ key: f.key, path: f.path })));
  let activeEl = null;
  for (const f of items) {
    const active = f.key === g.active;
    const dirty = isDirty(f);
    const main = el("button", {
      type: "button", class: "tab-main", role: "tab", "aria-selected": active ? "true" : "false",
      title: f.kind ? f.title : f.root + " / " + f.path,
      onclick: () => activateFile(f),
    }, el("span", { class: "title", text: f.kind ? f.title : names[f.key] }),
      el("span", { class: "tab-dirty", text: dirty ? "●" : "", title: dirty ? "alterações não salvas" : "", "aria-label": dirty ? "alterações não salvas" : "" }));
    const close = el("button", {
      type: "button", class: "tab-close", "aria-label": "Fechar " + (f.kind ? f.title : f.name), title: "Fechar (clique do meio ou Ctrl+W)", text: "×", onclick: () => closeFile(f),
    });
    const tab = el("div", { class: "tab file-tab" + (active ? " active" : "") + (f.missing ? " missing" : "") + (f.kind ? " special" : ""), draggable: true, "data-key": f.key }, main, close);
    tab.addEventListener("mousedown", (ev) => {
      if (ev.button === 1) ev.preventDefault(); // sem o "rolar" do clique do meio
    });
    tab.addEventListener("auxclick", (ev) => {
      if (ev.button !== 1) return;
      ev.preventDefault();
      closeFile(f);
    });
    tab.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      openTabMenu(ev.clientX, ev.clientY, f, main);
    });
    tab.addEventListener("dragstart", (ev) => {
      ev.dataTransfer.setData(FILE_DRAG_TYPE, f.key);
      ev.dataTransfer.effectAllowed = "move";
      tab.classList.add("dragging");
    });
    tab.addEventListener("dragend", () => tab.classList.remove("dragging"));
    tab.addEventListener("dragover", (ev) => {
      if (ev.dataTransfer && Array.from(ev.dataTransfer.types).includes(FILE_DRAG_TYPE)) {
        ev.preventDefault();
        ev.dataTransfer.dropEffect = "move";
      }
    });
    tab.addEventListener("drop", (ev) => {
      if (!ev.dataTransfer) return;
      const dragged = ev.dataTransfer.getData(FILE_DRAG_TYPE);
      if (!dragged || dragged === f.key) return;
      ev.preventDefault();
      const myGroup = ed.groups.indexOf(g);
      const from = g.tabs.indexOf(dragged);
      const at = g.tabs.indexOf(f.key);
      // vindo da esquerda do mesmo grupo cai depois; da direita (ou de outro grupo), antes
      moveFileTab(dragged, from >= 0 && from < at ? at + 1 : at, myGroup);
    });
    bar.append(tab);
    if (active) activeEl = tab;
  }
  bar.scrollLeft = keepScroll;
  if (ensureVisible && activeEl) {
    const left = activeEl.offsetLeft;
    const right = left + activeEl.offsetWidth;
    if (left < bar.scrollLeft) bar.scrollLeft = Math.max(0, left - 4);
    else if (right > bar.scrollLeft + bar.clientWidth) bar.scrollLeft = right - bar.clientWidth + 4;
  }
}

async function openFile(rel) {
  const key = absKey(ed.root, rel);
  const existing = fileByKey(key);
  if (existing) {
    activateFile(existing);
    return existing;
  }
  const f = newFileRecord(ed.root, rel, "code");
  ed.files.push(f);
  Tabs.open(curGroup(), key);
  ed.touchedRoots.add(normPath(ed.root));
  await activateFile(f);
  return f;
}

// Lê o arquivo do disco para a aba (1ª vez). 404 = "arquivo não existe mais"; outro erro deixa a aba para tentar de novo.
async function ensureLoaded(f) {
  if (f.loaded) return true;
  let data;
  try {
    data = await api("GET", "/api/files?root=" + encodeURIComponent(f.root) + "&path=" + encodeURIComponent(f.path));
  } catch (err) {
    if (err.status === 404) {
      f.missing = true;
      f.loaded = true;
      f.loadError = "";
      return true;
    }
    f.loadError = err.message;
    return false;
  }
  if (!data || data.type !== "file") {
    f.loadError = "isso não é um arquivo";
    return false;
  }
  f.loadError = "";
  f.loaded = true;
  fileFromResponse(f.root, f.path, data, f);
  return true;
}

async function activateFile(f) {
  const g = groupOf(f.key);
  ed.focusedGroup = ed.groups.indexOf(g);
  markFocusedPane();
  stashActive();
  Tabs.open(g, f.key);
  saveTabs();
  await showFile(f);
}

function showLoading(f, error) {
  const e = ed.els;
  e.wrap.hidden = true;
  e.preview.hidden = true;
  e.special.hidden = true;
  e.mdToggle.hidden = true;
  e.note.hidden = true;
  e.conflict.hidden = true;
  e.placeholder.hidden = false;
  e.placeholder.textContent = error ? "Não consegui abrir " + f.path + ": " + error : "carregando " + f.path + "…";
  renderEditorStatus();
}

function setEditorRoot(dir, opts) {
  const clean = String(dir || "").trim();
  if (clean === ed.root && !(opts && opts.typed)) return;
  ed.root = clean;
  ed.fe.rootInput.value = clean;
  ed.expanded = new Set();
  saveLayout();
  showPathEnd();
  ed.fe.rootInput.title = clean;
  buildTree().then((ok) => {
    if (ok && clean) addRecentDir(clean);
  });
  if (clean) restoreTabsForRoot(clean);
}

async function listDir(rel) {
  return api("GET", "/api/files?root=" + encodeURIComponent(ed.root) + "&path=" + encodeURIComponent(rel));
}

async function buildTree() {
  const tree = ed.fe.tree;
  ed.gen += 1;
  const gen = ed.gen;
  ed.dirUl = new Map();
  ed.shown = new Map();
  clear(tree);
  if (!ed.root) {
    tree.append(el("div", { class: "placeholder", text: "Defina a pasta do projeto (ou clique num chat que tenha uma)." }));
    return false;
  }
  const ul = el("ul", { role: "group" });
  tree.append(ul);
  return loadDirInto(ul, "", gen);
}

async function loadDirInto(ul, rel, gen) {
  ed.dirUl.set(rel, ul);
  clear(ul);
  ul.append(el("li", { class: "loading", text: "carregando..." }));
  let data;
  try {
    data = await listDir(rel);
  } catch (err) {
    if (gen !== ed.gen) return false;
    clear(ul);
    ul.append(el("li", { class: "tree-error", text: err.message }));
    return false;
  }
  if (gen !== ed.gen) return false;
  clear(ul);
  if (!data || data.type !== "dir") {
    ul.append(el("li", { class: "tree-error", text: "resposta inesperada do servidor" }));
    return false;
  }
  const entries = Array.isArray(data.entries) ? data.entries : [];
  if (!entries.length) ul.append(el("li", { class: "loading", text: "(vazia)" }));
  appendEntries(ul, rel, entries, 0, gen, !!data.truncated, TREE_CHUNK, null);
  return true;
}

// Recarrega a pasta raiz e as pastas abertas (uma por vez, pela fila): mantém abertas/fechadas
// e as páginas de "mostrar mais"; só a lista de cada pasta é refeita.
async function refreshDirInPlace(rel, gen) {
  const ul = ed.dirUl.get(rel);
  if (!ul || !ul.isConnected) return;
  let data;
  try {
    data = await listDir(rel);
  } catch (err) {
    return;
  }
  if (gen !== ed.gen || !data || data.type !== "dir" || !ul.isConnected) return;
  const reuse = new Map();
  for (const li of Array.from(ul.children)) {
    if (li.dataset && li.dataset.dirName) reuse.set(li.dataset.dirName, li);
  }
  while (ul.firstChild) ul.removeChild(ul.firstChild); // os <li> reaproveitados seguem vivos em `reuse`
  const entries = Array.isArray(data.entries) ? data.entries : [];
  if (!entries.length) ul.append(el("li", { class: "loading", text: "(vazia)" }));
  appendEntries(ul, rel, entries, 0, gen, !!data.truncated, Math.max(TREE_CHUNK, ed.shown.get(rel) || 0), reuse);
}

async function refreshTree() {
  if (!ed.root) return;
  if (ed.refreshing) {
    ed.refreshAgain = true;
    return;
  }
  ed.refreshing = true;
  try {
    do {
      ed.refreshAgain = false;
      const gen = ed.gen;
      const rels = ["", ...Array.from(ed.expanded).sort((a, b) => a.length - b.length)];
      for (const rel of rels) {
        if (gen !== ed.gen) break;
        await refreshDirInPlace(rel, gen);
      }
    } while (ed.refreshAgain);
  } finally {
    ed.refreshing = false;
  }
}

function scheduleTreeRefresh(view) {
  if (!ed.root || !view.chat.project_dir || normPath(view.chat.project_dir) !== normPath(ed.root)) return;
  if (ed.refreshTimer) return;
  ed.refreshTimer = setTimeout(() => {
    ed.refreshTimer = null;
    refreshTree();
  }, 1000);
}

function joinRel(rel, name) {
  return rel ? rel + "/" + name : name;
}

function appendEntries(ul, rel, entries, from, gen, truncated, limit, reuse) {
  const to = Math.min(entries.length, from + limit);
  ed.shown.set(rel, to);
  for (let i = from; i < to; i += 1) {
    const entry = entries[i];
    const childRel = joinRel(rel, entry.name);
    if (entry.type === "dir" && reuse && reuse.has(entry.name)) {
      ul.append(reuse.get(entry.name));
      continue;
    }
    const li = el("li", { role: "treeitem" });
    if (entry.type === "dir") {
      li.dataset.dirName = entry.name;
      const btn = el("button", { type: "button", class: "dir-btn", "aria-expanded": "false", text: "▸ " + entry.name });
      const sub = el("ul", { role: "group", hidden: true });
      const toggle = async (open) => {
        if (open) {
          btn.setAttribute("aria-expanded", "true");
          btn.textContent = "▾ " + entry.name;
          sub.hidden = false;
          ed.expanded.add(childRel);
          if (!sub.dataset.loaded) {
            sub.dataset.loaded = "1";
            await loadDirInto(sub, childRel, gen);
          }
        } else {
          btn.setAttribute("aria-expanded", "false");
          btn.textContent = "▸ " + entry.name;
          sub.hidden = true;
          ed.expanded.delete(childRel);
        }
        saveLayout();
      };
      decorateTreeButton(btn, childRel, "dir");
      btn.addEventListener("click", () => {
        selectItem(childRel, "dir");
        toggle(btn.getAttribute("aria-expanded") !== "true");
      });
      li.append(btn, sub);
      if (ed.expanded.has(childRel)) toggle(true);
    } else {
      const fileBtn = el("button", {
        type: "button", text: entry.name, title: childRel + (typeof entry.size === "number" ? " · " + fmtSize(entry.size) : ""),
        onclick: () => {
          selectItem(childRel, "file");
          openFile(childRel);
        },
      });
      decorateTreeButton(fileBtn, childRel, "file");
      li.append(fileBtn);
    }
    ul.append(li);
  }
  if (to < entries.length) {
    const more = el("li", { class: "more" });
    more.append(el("button", {
      type: "button", text: "mostrar mais " + Math.min(TREE_CHUNK, entries.length - to) + " (faltam " + (entries.length - to) + ")",
      onclick: () => {
        more.remove();
        appendEntries(ul, rel, entries, to, gen, truncated, TREE_CHUNK, null);
      },
    }));
    ul.append(more);
  } else if (truncated) {
    ul.append(el("li", { class: "more-note", text: "lista cortada pelo servidor (pasta muito grande)" }));
  }
}

function detectEol(raw) {
  const crlf = (raw.match(/\r\n/g) || []).length;
  const lf = (raw.match(/\n/g) || []).length - crlf;
  const cr = (raw.match(/\r/g) || []).length - crlf;
  if (cr > 0 || (crlf > 0 && lf > 0)) return { mixed: true, eol: "\n" };
  return { mixed: false, eol: crlf > 0 ? "\r\n" : "\n" };
}

function fileFromResponse(root, rel, data, prev) {
  const f = prev || { key: absKey(root, rel), root, path: rel, name: rel.split("/").pop(), cursor: 0, scroll: 0 };
  f.loaded = true;
  f.missing = false;
  f.mtime = data.mtime;
  f.size = data.size;
  f.binary = !!data.binary;
  f.truncated = !!data.truncated;
  f.readonly = !!data.readonly || f.binary;
  f.reason = data.reason || "";
  f.eol = "\n";
  f.diskNote = false;
  f.conflict = null;
  let text = "";
  if (!f.binary && typeof data.content === "string") {
    const kind = detectEol(data.content);
    f.eol = kind.eol;
    text = data.content.replace(/\r\n/g, "\n");
    if (kind.mixed) {
      f.readonly = true;
      f.reason = "fins de linha misturados (CRLF e LF): salvar aqui os uniformizaria. Use “abrir no Cursor” para editar.";
    }
  }
  f.base = text;
  f.draft = text;
  return f;
}

function stashActive() {
  const f = activeFile();
  if (f && !f.kind && f.loaded && !f.missing && !f.binary) {
    if (f.view === "preview") {
      f.previewScroll = ed.els.preview.scrollTop;
    } else {
      f.cursor = ed.els.text.selectionStart;
      f.scroll = ed.els.text.scrollTop;
    }
  }
}

// Mostra a aba `f` no painel do grupo dela (ou o painel `gi` vazio, quando f é nulo).
function showFile(f, gi) {
  const i = gi !== undefined ? gi : (f ? groupIndexOf(f.key) : ed.focusedGroup);
  return withGroup(i, () => showFileHere(f));
}

function showFileHere(f) {
  const e = ed.els;
  e.special.hidden = true;
  if (!f) {
    e.wrap.hidden = true;
    e.preview.hidden = true;
    e.mdToggle.hidden = true;
    e.placeholder.hidden = false;
    e.placeholder.textContent = "Abra um arquivo pela árvore.";
    e.note.hidden = true;
    e.conflict.hidden = true;
    renderFileTabs(true);
    renderEditorStatus();
    return Promise.resolve();
  }
  if (f.kind) {
    showSpecial(f);
    return Promise.resolve();
  }
  if (!f.loaded) {
    renderFileTabs(true);
    showLoading(f, "");
    return ensureLoaded(f).then((ok) => {
      if (!ed.files.includes(f)) return;
      if (!ok) {
        notice("Não consegui abrir " + f.path + ": " + f.loadError, "error");
        if (isActive(f)) inFile(f, () => showLoading(f, f.loadError));
        return;
      }
      if (isActive(f)) showFile(f);
    });
  }
  if (f.missing && !isDirty(f)) {
    e.wrap.hidden = true;
    e.preview.hidden = true;
    e.mdToggle.hidden = true;
    e.placeholder.hidden = false;
    e.placeholder.textContent = "Arquivo não existe mais: " + f.path + ". Ele foi apagado ou movido; feche a aba ou espere ele voltar.";
  } else if (f.binary) {
    e.wrap.hidden = true;
    e.preview.hidden = true;
    e.mdToggle.hidden = true;
    e.placeholder.hidden = false;
    e.placeholder.textContent = "Arquivo binário: não dá para editar aqui. Use “abrir no Cursor”.";
  } else {
    e.placeholder.hidden = true;
    e.text.value = f.draft;
    e.text.readOnly = f.readonly;
    const isMd = LANG_BY_EXT[extOf(f.name)] === "markdown";
    e.mdToggle.hidden = !isMd;
    if (!isMd) f.view = "code";
    applyFileView(f);
  }
  renderFileNotes(f);
  renderFileTabs(true);
  renderEditorStatus();
  return Promise.resolve();
}

// ---- abas especiais (comparar, referências, linha do tempo): só leitura, não voltam ao reabrir o cockpit

function openSpecial(spec) {
  const f = Object.assign({
    key: "special:" + (ed.specialSeq += 1), root: "", path: spec.title, name: spec.title, loaded: true, missing: false,
    readonly: true, binary: false, base: "", draft: "", diskNote: false, conflict: null, view: "code",
  }, spec);
  ed.files.push(f);
  Tabs.open(curGroup(), f.key);
  activateFile(f);
  return f;
}

function splitLines(text) {
  const lines = String(text).replace(/\r\n/g, "\n").split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  return lines;
}

// linhas lado a lado a partir do diff do jsdiff (web/vendor/diff.min.js); trecho trocado = removido ao lado do adicionado
function diffRows(left, right) {
  const parts = window.Diff.diffLines(String(left).replace(/\r\n/g, "\n"), String(right).replace(/\r\n/g, "\n"));
  const rows = [];
  let ln = 1;
  let rn = 1;
  let changed = false;
  for (let i = 0; i < parts.length; i += 1) {
    const p = parts[i];
    if (p.removed) {
      const del = splitLines(p.value);
      const next = parts[i + 1];
      const add = next && next.added ? splitLines(next.value) : [];
      if (add.length) i += 1;
      changed = true;
      for (let k = 0; k < Math.max(del.length, add.length); k += 1) {
        rows.push({
          ln: k < del.length ? ln + k : "", lt: k < del.length ? del[k] : "", lc: k < del.length ? "del" : "none",
          rn: k < add.length ? rn + k : "", rt: k < add.length ? add[k] : "", rc: k < add.length ? "add" : "none",
        });
      }
      ln += del.length;
      rn += add.length;
    } else if (p.added) {
      const add = splitLines(p.value);
      changed = true;
      add.forEach((line, k) => rows.push({ ln: "", lt: "", lc: "none", rn: rn + k, rt: line, rc: "add" }));
      rn += add.length;
    } else {
      splitLines(p.value).forEach((line) => {
        rows.push({ ln, lt: line, lc: "same", rn, rt: line, rc: "same" });
        ln += 1;
        rn += 1;
      });
    }
  }
  return { rows, changed };
}

function diffNodes(f) {
  if (typeof window.Diff !== "object" || window.Diff === null || typeof window.Diff.diffLines !== "function") {
    return [el("div", { class: "hint", text: "Comparação indisponível: a biblioteca de web/vendor não carregou." })];
  }
  if (f.left.length + f.right.length > DIFF_MAX_CHARS) {
    return [el("div", { class: "hint", text: "Arquivos grandes demais para comparar aqui (acima de " + Math.round(DIFF_MAX_CHARS / 1000) + " mil caracteres no total)." })];
  }
  const { rows, changed } = diffRows(f.left, f.right);
  const body = el("tbody");
  for (const r of rows) {
    body.append(el("tr", null,
      el("td", { class: "ln", text: String(r.ln) }), el("td", { class: "code " + r.lc, text: r.lt }),
      el("td", { class: "ln", text: String(r.rn) }), el("td", { class: "code " + r.rc, text: r.rt })));
  }
  return [
    el("div", { class: "diff-head" },
      el("span", { text: f.leftLabel }), el("span", { text: f.rightLabel }),
      el("span", { class: "diff-note", text: changed ? "" : "sem diferenças" })),
    el("div", { class: "diff-scroll" }, el("table", { class: "diff-table" }, body)),
  ];
}

function listNodes(f) {
  const out = [];
  if (f.message) out.push(el("p", { class: "hint", text: f.message }));
  const ul = el("ul", { class: "list-view" });
  for (const item of f.items) {
    ul.append(el("li", null, el("button", { type: "button", onclick: item.onclick, title: item.tip || "" },
      el("span", { class: "li-main", text: item.title }), el("span", { class: "li-sub", text: item.sub || "" }))));
  }
  out.push(ul);
  return out;
}

function showSpecial(f) {
  const e = ed.els;
  e.wrap.hidden = true;
  e.preview.hidden = true;
  e.placeholder.hidden = true;
  e.mdToggle.hidden = true;
  e.note.hidden = true;
  e.conflict.hidden = true;
  clear(e.special);
  for (const node of f.kind === "diff" ? diffNodes(f) : listNodes(f)) e.special.append(node);
  e.special.hidden = false;
  renderFileTabs(true);
  renderEditorStatus();
}

// ---- cor de sintaxe e preview (bibliotecas em web/vendor, sem CDN)

function extOf(name) {
  const at = String(name || "").lastIndexOf(".");
  return at < 0 ? "" : name.slice(at + 1).toLowerCase();
}

// Cor só em arquivo editável, de linguagem conhecida, com as bibliotecas carregadas e abaixo do teto.
function colorMode(f, length) {
  const lang = LANG_BY_EXT[extOf(f.name)];
  const libs = typeof window.hljs === "object" && window.hljs !== null && typeof window.DOMPurify === "function";
  if (!lang || !libs || f.readonly || f.binary) return { on: false, skipped: false, lang };
  if (length > HL_MAX_CHARS) return { on: false, skipped: true, lang };
  return { on: true, skipped: false, lang };
}

function paintMirror(f) {
  const e = ed.els;
  const code = e.text.value;
  const mode = colorMode(f, code.length);
  f.hlSkipped = mode.skipped;
  if (!mode.on) {
    e.wrap.classList.add("plain");
    clear(e.mirrorCode);
    return;
  }
  let html;
  try {
    html = window.hljs.highlight(code, { language: mode.lang === "toml" ? "ini" : mode.lang, ignoreIllegals: true }).value;
  } catch (err) {
    e.wrap.classList.add("plain");
    clear(e.mirrorCode);
    return;
  }
  // a saída do hljs já vem escapada; passa pelo DOMPurify mesmo assim (só <span class>) e entra como nós, sem innerHTML
  const frag = window.DOMPurify.sanitize(html, { RETURN_DOM_FRAGMENT: true, ALLOWED_TAGS: ["span"], ALLOWED_ATTR: ["class"] });
  clear(e.mirrorCode);
  e.mirrorCode.append(frag);
  if (code.endsWith("\n") || code === "") e.mirrorCode.append(document.createTextNode(" ")); // a última linha vazia ocupa altura
  e.wrap.classList.remove("plain");
  syncMirror();
}

let mirrorQueued = false;

function scheduleMirror() {
  if (mirrorQueued) return;
  mirrorQueued = true;
  requestAnimationFrame(() => {
    mirrorQueued = false;
    const f = activeFile();
    if (!f || f.view === "preview") return;
    const before = f.hlSkipped;
    paintMirror(f);
    if (before !== f.hlSkipped) renderFileNotes(f);
  });
}

function syncMirror(els) {
  const e = els || ed.els;
  e.mirror.scrollTop = e.text.scrollTop;
  e.mirror.scrollLeft = e.text.scrollLeft;
}

let mdEngine = null;

function markdownEngine() {
  if (mdEngine) return mdEngine;
  if (typeof window.markdownit !== "function") return null;
  // html:true só é aceitável porque TODA a saída passa pelo DOMPurify (renderPreview)
  const md = window.markdownit({
    html: true, linkify: false, breaks: false,
    highlight(str, lang) {
      if (window.hljs && lang && window.hljs.getLanguage(lang)) {
        try {
          return window.hljs.highlight(str, { language: lang, ignoreIllegals: true }).value;
        } catch (err) {
          return "";
        }
      }
      return ""; // "" = o markdown-it escapa sozinho
    },
  });
  // Imagens não são buscadas (nem relativas, nem absolutas): ficam como texto.
  md.renderer.rules.image = (tokens, idx) => {
    const tok = tokens[idx];
    const label = tok.content || tok.attrGet("src") || "";
    return '<span class="md-img">[imagem não carregada: ' + md.utils.escapeHtml(label) + "]</span>";
  };
  mdEngine = md;
  return md;
}

const PURIFY_PREVIEW = {
  RETURN_DOM_FRAGMENT: true,
  USE_PROFILES: { html: true },
  FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select", "option", "link", "meta", "base", "img", "picture",
    "source", "video", "audio", "iframe", "object", "embed", "svg", "math", "script"],
  FORBID_ATTR: ["style", "srcset", "src", "action", "formaction"],
};

let purifyHooked = false;

function hookPurify() {
  if (purifyHooked || typeof window.DOMPurify !== "function") return;
  purifyHooked = true;
  // Link: só http/https/mailto ficam clicáveis, em janela nova e sem acesso ao cockpit; o resto (relativo,
  // javascript:, etc.) perde o href e fica como texto inerte.
  window.DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    if (node.nodeName !== "A") return;
    const href = node.getAttribute("href") || "";
    if (/^(https?:|mailto:)/i.test(href)) {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
    } else {
      node.removeAttribute("href");
      node.removeAttribute("target");
      node.setAttribute("title", "link inativo no preview");
    }
  });
}

function renderPreview(f) {
  const box = ed.els.preview;
  clear(box);
  const md = markdownEngine();
  if (!md || typeof window.DOMPurify !== "function") {
    box.append(el("div", { class: "hint", text: "Preview indisponível: as bibliotecas de web/vendor não carregaram. Use o modo código." }));
    return;
  }
  if (f.draft.length > PREVIEW_MAX_CHARS) {
    box.append(el("div", { class: "hint", text: "Arquivo grande demais para o preview (acima de " + Math.round(PREVIEW_MAX_CHARS / 1000) + " KB). Use o modo código." }));
    return;
  }
  hookPurify();
  box.append(window.DOMPurify.sanitize(md.render(f.draft), PURIFY_PREVIEW));
}

function applyFileView(f) {
  const e = ed.els;
  const preview = f.view === "preview" && !e.mdToggle.hidden;
  e.wrap.hidden = preview;
  e.preview.hidden = !preview;
  e.codeBtn.setAttribute("aria-pressed", preview ? "false" : "true");
  e.previewBtn.setAttribute("aria-pressed", preview ? "true" : "false");
  if (preview) {
    renderPreview(f);
    e.preview.scrollTop = f.previewScroll || 0;
    return;
  }
  paintMirror(f);
  e.text.scrollTop = f.scroll || 0;
  try {
    e.text.setSelectionRange(f.cursor || 0, f.cursor || 0);
  } catch (err) {
    /* seleção não é essencial */
  }
  syncMirror();
}

function setFileView(f, view) {
  if (!f || f.view === view) return;
  stashActive();
  f.view = view;
  applyFileView(f);
  renderFileNotes(f);
  saveTabs();
}

function renderFileNotes(f) {
  const e = ed.els;
  clear(e.note);
  const lines = [];
  if (f.readonly && f.reason) lines.push("Somente leitura: " + f.reason);
  else if (f.readonly) lines.push("Somente leitura.");
  if (f.missing) lines.push("Arquivo não existe mais no disco; as suas edições seguem só aqui.");
  if (f.truncated && !f.readonly) lines.push("Arquivo cortado pelo servidor.");
  if (f.hlSkipped && f.view !== "preview") lines.push("Arquivo grande: sem cores de sintaxe (o limite é " + Math.round(HL_MAX_CHARS / 1000) + " mil caracteres). Dá para editar normalmente.");
  if (f.diskNote) {
    const row = el("div", { class: "row" },
      el("span", { text: "O arquivo mudou no disco (por exemplo, o agente editou) e você tem edições não salvas aqui." }),
      el("button", { type: "button", text: "recarregar (descarta as minhas)", onclick: () => reloadFile(f, false) }),
      el("button", { type: "button", text: "manter as minhas", onclick: () => { f.diskNote = false; renderFileNotes(f); } }));
    e.note.append(row);
  }
  for (const line of lines) e.note.append(el("div", { text: line }));
  e.note.hidden = !e.note.firstChild;

  clear(e.conflict);
  if (f.conflict) {
    const nowDisk = (f.conflict.mtime ? "modificado às " + fmtMtime(f.conflict.mtime) : "") + (typeof f.conflict.size === "number" ? " · " + fmtSize(f.conflict.size) : "");
    e.conflict.append(
      el("div", { text: "O arquivo mudou no disco desde que você o abriu" + (nowDisk ? " (agora: " + nowDisk + ")" : "") + ". Nada foi salvo." }),
      el("div", { class: "row" },
        el("button", { type: "button", text: "salvar mesmo assim", onclick: () => saveFile(f, true) }),
        el("button", { type: "button", text: "recarregar do disco", onclick: () => reloadFile(f, false) }),
        el("button", { type: "button", text: "cancelar", onclick: () => { f.conflict = null; renderFileNotes(f); } })));
  }
  e.conflict.hidden = !f.conflict;
}

function fmtMtime(seconds) {
  const v = Number(seconds);
  return Number.isFinite(v) ? hhmm(v > 1e11 ? v / 1000 : v) : "?";
}

function renderEditorStatus() {
  const e = ed.els;
  const f = activeFile();
  if (!f) {
    e.status.textContent = ed.root ? "pasta: " + ed.root : "";
    e.saveBtn.disabled = true;
    e.reloadBtn.disabled = true;
    return;
  }
  if (f.kind) {
    e.status.textContent = f.title;
    e.saveBtn.disabled = true;
    e.reloadBtn.disabled = true;
    return;
  }
  const bits = [f.path];
  if (f.missing) bits.push("não existe mais");
  if (typeof f.size === "number") bits.push(fmtSize(f.size));
  if (f.mtime) bits.push("no disco às " + fmtMtime(f.mtime));
  if (f.eol === "\r\n") bits.push("CRLF");
  if (isDirty(f)) bits.push("não salvo");
  e.status.textContent = bits.join(" · ");
  e.saveBtn.disabled = f.readonly || !isDirty(f);
  e.reloadBtn.disabled = !f.loaded;
}

async function closeFile(f) {
  if (isDirty(f)) {
    activateFile(f); // mostra qual aba está perguntando
    const answer = await askChoice({
      title: "Alterações não salvas",
      message: "“" + f.name + "” tem alterações que ainda não foram salvas. O que fazer?",
      buttons: [{ id: "save", label: "Salvar" }, { id: "discard", label: "Descartar" }, { id: "cancel", label: "Cancelar" }],
      cancel: "cancel",
    });
    if (answer === "cancel") return false;
    if (answer === "save") {
      await saveFile(f, false);
      if (isDirty(f)) return false; // não salvou (conflito ou erro): a aba fica aberta, com o aviso à vista
    }
  }
  removeTab(f);
  return true;
}

// Fecha várias abas, uma a uma; a que tem alteração não salva pergunta (Salvar / Descartar / Cancelar) e
// Cancelar (ou falha ao salvar) para o resto. Devolve false se parou antes do fim.
async function closeMany(list) {
  for (const f of list) {
    if (!ed.files.includes(f)) continue;
    if (!(await closeFile(f))) return false;
  }
  return true;
}

// Tira a aba do grupo (sem perguntar nada): fechar, ou o arquivo foi apagado/movido pelo dono.
function removeTab(f) {
  const gi = groupIndexOf(f.key);
  const g = ed.groups[gi];
  const wasActive = g.active === f.key;
  Tabs.close(g, f.key);
  const at = ed.files.indexOf(f);
  if (at >= 0) ed.files.splice(at, 1);
  if (g.tabs.length === 0 && ed.groups.length > 1) {
    collapseEmptyGroups();
    renderFileTabs(true);
  } else if (wasActive) {
    showFile(g.active ? fileByKey(g.active) : null, gi);
  } else {
    renderFileTabs(false);
  }
  saveTabs();
}

function saveActive(force) {
  const f = activeFile();
  if (f) saveFile(f, force);
}

async function saveFile(f, force) {
  if (f.readonly || f.binary) return;
  const content = f.eol === "\r\n" ? f.draft.replace(/\n/g, "\r\n") : f.draft;
  const body = { root: f.root, path: f.path, content, expected_mtime: f.mtime, expected_size: f.size };
  if (force) body.force = true;
  try {
    const res = await api("PUT", "/api/files", body, 60000);
    f.base = f.draft;
    f.mtime = res.mtime;
    f.size = res.size;
    f.conflict = null;
    f.diskNote = false;
    f.missing = false;
    notice("Salvo: " + f.path);
  } catch (err) {
    if (err.status === 409) {
      f.conflict = { mtime: err.data && err.data.mtime, size: err.data && err.data.size };
    } else if (err.status === 413) {
      notice("Arquivo grande demais para salvar por aqui (limite de 2 MB).", "error");
    } else {
      notice("Não consegui salvar " + f.path + ": " + err.message, "error");
    }
  }
  refreshView(f);
  renderFileTabs(false);
}

// notas e status do painel onde `f` é a aba ativa
function refreshView(f) {
  if (isActive(f)) {
    inFile(f, () => {
      renderFileNotes(f);
      renderEditorStatus();
    });
  }
}

async function reloadFile(f, askIfDirty) {
  if (askIfDirty && isDirty(f)) {
    const answer = await askChoice({
      title: "Recarregar do disco",
      message: "Descartar as alterações não salvas de “" + f.name + "” e recarregar do disco?",
      buttons: [{ id: "discard", label: "Descartar e recarregar" }, { id: "cancel", label: "Cancelar" }],
      cancel: "cancel",
    });
    if (answer !== "discard") return;
  }
  let data;
  try {
    data = await api("GET", "/api/files?root=" + encodeURIComponent(f.root) + "&path=" + encodeURIComponent(f.path));
  } catch (err) {
    if (err.status === 404) {
      markMissing(f);
      return;
    }
    notice("Não consegui recarregar " + f.path + ": " + err.message, "error");
    return;
  }
  if (isActive(f)) inFile(f, stashActive);
  fileFromResponse(f.root, f.path, data, f);
  if (isActive(f)) showFile(f);
  else renderFileTabs(false);
}

// O arquivo sumiu do disco com a aba aberta: a aba fica, marcada como "não existe mais".
function markMissing(f) {
  if (!ed.files.includes(f) || f.missing) return;
  f.missing = true;
  f.conflict = null;
  f.diskNote = false;
  if (isActive(f)) showFile(f);
  else renderFileTabs(false);
}

// Confere no disco os arquivos abertos que `pick` aceita (um por vez; a ativa primeiro). Sem edição não salva:
// recarrega sozinho. Com edição não salva: NUNCA sobrescreve; `opts.noteDirty` (depois de o agente editar) mostra
// o aviso "mudou no disco"; sem ele, o conflito aparece só ao salvar (409), como sempre.
async function checkOpenFiles(pick, opts) {
  const o = opts || {};
  const act = curGroup().active;
  const list = ed.files.filter((f) => !f.kind && f.loaded && pick(f)).sort((a, b) => (b.key === act) - (a.key === act));
  for (const f of list.slice(0, o.limit || 10)) {
    let data;
    try {
      data = await api("GET", "/api/files?root=" + encodeURIComponent(f.root) + "&path=" + encodeURIComponent(f.path));
    } catch (err) {
      if (err.status === 404 && !isDirty(f)) markMissing(f);
      continue;
    }
    if (!data || data.type !== "file" || (data.mtime === f.mtime && data.size === f.size && !f.missing)) continue;
    if (!ed.files.includes(f)) continue;
    if (isDirty(f)) {
      if (o.noteDirty !== false) {
        f.diskNote = true;
        if (isActive(f)) inFile(f, () => renderFileNotes(f));
      }
    } else {
      if (isActive(f)) inFile(f, stashActive);
      fileFromResponse(f.root, f.path, data, f);
      if (isActive(f)) showFile(f);
      else renderFileTabs(false);
      notice("O arquivo " + f.path + " mudou no disco e foi recarregado.");
    }
  }
}

// Vigia o disco: a aba ativa (sem alteração local) a cada poucos segundos e todas as abas lidas quando a janela volta ao foco.
function startDiskWatch() {
  let busy = false;
  const run = async (pick, opts) => {
    if (busy) return;
    busy = true;
    try {
      await checkOpenFiles(pick, opts);
    } finally {
      busy = false;
    }
  };
  setInterval(() => {
    if (document.hidden) return;
    const actives = ed.groups.map((g) => (g.active ? fileByKey(g.active) : null)).filter((f) => f && !f.kind && f.loaded && !isDirty(f));
    if (actives.length) run((x) => actives.includes(x), { noteDirty: false });
  }, DISK_CHECK_MS);
  window.addEventListener("focus", () => run((x) => !isDirty(x), { noteDirty: false, limit: 40 }));
}

// Teclas do leitor. Ctrl+W e Ctrl+Tab o navegador costuma guardar para ele: onde ele deixar, funcionam;
// Alt+W e Alt+PageUp/PageDown fazem o mesmo em qualquer janela.
function readerKeys(ev) {
  const ae = document.activeElement;
  const inScope = !ae || ae === document.body || ui.readerArea.contains(ae) || ui.filesArea.contains(ae);
  if (!inScope || ui.confirmDlg) return;
  const key = ev.key.length === 1 ? ev.key.toLowerCase() : ev.key;
  const close = key === "w" && !ev.shiftKey && ev.ctrlKey !== ev.altKey && !ev.metaKey;
  let step = 0;
  if (ev.ctrlKey && !ev.altKey && key === "Tab") step = ev.shiftKey ? -1 : 1;
  else if (ev.altKey && !ev.ctrlKey && key === "PageDown") step = 1;
  else if (ev.altKey && !ev.ctrlKey && key === "PageUp") step = -1;
  const mod = ev.ctrlKey || ev.metaKey;
  const f0 = activeFile();
  if (f0 && !f0.kind && ev.altKey && ev.shiftKey && key === "c") { // mesmos atalhos da árvore, na aba em foco
    ev.preventDefault();
    copyToClipboard(mod ? f0.path : absPathOf(f0.path, f0.root), tabAnchor(f0));
  } else if (f0 && !f0.kind && ev.altKey && ev.shiftKey && !mod && key === "r") {
    ev.preventDefault();
    actServer("reveal", f0.path, null, f0.root);
  } else if (close) {
    const f = activeFile();
    if (!f) return;
    ev.preventDefault();
    closeFile(f);
  } else if (step) {
    const g = curGroup();
    if (g.tabs.length < 2) return;
    ev.preventDefault();
    const prev = g.active;
    const next = fileByKey(Tabs.cycle(g, step));
    g.active = prev; // quem troca a ativa é o activateFile (guarda a rolagem da aba que sai)
    if (next) activateFile(next);
  }
}

async function openInEditor(file) {
  const f = file && file.path ? file : activeFile();
  const root = f ? f.root : ed.root;
  if (!root) {
    notice("Defina a pasta do projeto antes.", "error");
    return;
  }
  const body = { root };
  if (f) body.path = f.path;
  try {
    const res = await api("POST", "/api/open-in-editor", body);
    notice("Aberto no " + (res.editor || "editor") + ".");
  } catch (err) {
    notice(err.message, "error");
  }
}

// ------------------------------------------------------------------ botão direito e atalhos da árvore (Story 9.3)
// Ações DELE, valem em qualquer modo do chat. A lógica e as travas ficam no servidor (cockpit/file_actions.py);
// aqui só pedimos, mostramos o erro claro e arrumamos abas e árvore.

function parentRelOf(rel) {
  return rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/")) : "";
}

function absPathOf(rel, root) {
  const base = (root || ed.root).replace(/[\\/]+$/, "");
  return rel ? base + "\\" + rel.split("/").join("\\") : base;
}

function failNotice(err) {
  notice(err && err.message ? err.message : String(err), "error");
}

function post(action, body) {
  return api("POST", "/api/files/" + action, Object.assign({ root: ed.root }, body), 60000);
}

// "✓ copiado" pequeno ao lado do item (a linha da árvore ou a aba) por ~1,5 s; nada na faixa de cima.
// Só um por vez; sem item visível, fica no canto de baixo da janela.
const TICK_MS = 1500;
let tickEl = null;
let tickTimer = null;

function flashTick(anchor, text) {
  if (tickEl) tickEl.remove();
  clearTimeout(tickTimer);
  const span = el("span", { class: "ok-tick", role: "status", text });
  document.body.append(span);
  const r = anchor && anchor.isConnected ? anchor.getBoundingClientRect() : null;
  if (r && r.width > 0) {
    const w = span.offsetWidth;
    const h = span.offsetHeight;
    span.style.left = Math.max(4, Math.min(r.right + 6, window.innerWidth - w - 4)) + "px";
    span.style.top = Math.max(4, Math.min(r.top + (r.height - h) / 2, window.innerHeight - h - 4)) + "px";
  } else {
    span.classList.add("floating");
  }
  tickEl = span;
  tickTimer = setTimeout(() => {
    span.remove();
    if (tickEl === span) tickEl = null;
  }, TICK_MS);
}

function treeAnchor(rel) {
  return (rel ? treeButton(rel) : null) || ed.fe.rootInput || ed.fe.tree;
}

function tabAnchor(f) {
  const tabs = document.querySelectorAll(".file-tab");
  return Array.from(tabs).find((t) => t.dataset.key === f.key) || null;
}

// Copia e mostra o ✓ em `anchor`. Se o navegador negar, o erro continua na faixa de cima, em vermelho.
async function copyToClipboard(text, anchor, tickText) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (err) {
    const box = el("textarea", { class: "clip-tmp", "aria-hidden": "true", tabindex: "-1" });
    box.value = text;
    document.body.append(box);
    box.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (err2) {
      ok = false;
    }
    box.remove();
    if (!ok) {
      notice("O navegador não deixou copiar. O texto era: " + text, "error");
      return;
    }
  }
  flashTick(anchor, tickText || "✓ copiado");
}

function treeButton(rel) {
  return Array.from(ed.fe.tree.querySelectorAll("button[data-rel]")).find((b) => b.dataset.rel === rel) || null;
}

function markTreeButton(btn, rel) {
  btn.classList.toggle("selected", !!ed.sel && ed.sel.rel === rel);
  btn.classList.toggle("cut", !!ed.clip && ed.clip.mode === "cut" && ed.clip.rel === rel && normPath(ed.clip.root) === normPath(ed.root));
}

function markTree() {
  for (const b of ed.fe.tree.querySelectorAll("button[data-rel]")) markTreeButton(b, b.dataset.rel);
}

function selectItem(rel, kind) {
  ed.sel = { rel, kind };
  markTree();
}

// Cada nome da árvore: seleciona ao clicar e abre o menu no botão direito.
function decorateTreeButton(btn, rel, kind) {
  btn.dataset.rel = rel;
  btn.dataset.kind = kind;
  markTreeButton(btn, rel);
  btn.addEventListener("contextmenu", (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    selectItem(rel, kind);
    openTreeMenu(ev.clientX, ev.clientY, { rel, kind });
  });
}

function destDirFor(target) {
  if (!target || target.kind === "root") return "";
  return target.kind === "dir" ? target.rel : parentRelOf(target.rel);
}

async function reloadTree(openDirs) {
  for (const d of openDirs || []) {
    let at = d;
    while (at) {
      ed.expanded.add(at);
      at = parentRelOf(at);
    }
  }
  await buildTree();
  const btn = ed.sel ? treeButton(ed.sel.rel) : null;
  if (btn) btn.focus();
  else ed.fe.tree.focus();
}

// abas abertas acompanham o arquivo/pasta renomeado ou movido (o texto não salvo vai junto)
function remapTabs(oldRel, newRel) {
  const rk = normPath(ed.root);
  for (const f of ed.files) {
    if (f.kind || normPath(f.root) !== rk) continue;
    if (f.path !== oldRel && !f.path.startsWith(oldRel + "/")) continue;
    const g = groupOf(f.key);
    const at = g.tabs.indexOf(f.key);
    const was = f.key;
    f.path = newRel + f.path.slice(oldRel.length);
    f.name = f.path.split("/").pop();
    f.key = absKey(f.root, f.path);
    if (at >= 0) g.tabs[at] = f.key;
    if (g.active === was) g.active = f.key;
  }
  if (ed.sel && (ed.sel.rel === oldRel || ed.sel.rel.startsWith(oldRel + "/"))) ed.sel = { rel: newRel + ed.sel.rel.slice(oldRel.length), kind: ed.sel.kind };
  if (ed.compareSel && (ed.compareSel.rel === oldRel || ed.compareSel.rel.startsWith(oldRel + "/"))) ed.compareSel = null;
  renderFileTabs(false);
  ed.groups.forEach((g, i) => withGroup(i, renderEditorStatus));
  saveTabs();
}

function tabsUnder(rel) {
  const rk = normPath(ed.root);
  return ed.files.filter((f) => !f.kind && normPath(f.root) === rk && (f.path === rel || f.path.startsWith(rel + "/")));
}

// ---- as ações

async function previewFile(f) {
  await activateFile(f);
  if (LANG_BY_EXT[extOf(f.name)] === "markdown" && f.loaded && !f.binary && !f.missing) inFile(f, () => setFileView(f, "preview"));
}

async function actPreview(rel) {
  const f = await openFile(rel);
  if (f) previewFile(f);
}

function sideTab(f) {
  let dst;
  if (ed.groups.length === 1) dst = addGroup();
  else dst = groupIndexOf(f.key) === 0 ? 1 : 0;
  relocateTab(f, dst, undefined, true);
}

async function actSide(rel) {
  const f = await openFile(rel);
  if (f) sideTab(f);
}

async function actServer(action, rel, okText, root) {
  try {
    await post(action, root ? { rel, root } : { rel });
    if (okText) notice(okText);
  } catch (err) {
    failNotice(err);
  }
}

function actCompareSelect(rel) {
  ed.compareSel = { rel, name: rel.split("/").pop() };
  notice("Selecionado para comparar: " + rel + ". Agora clique com o botão direito em outro arquivo e escolha “Comparar com o selecionado”.");
}

// texto atual de um arquivo: o da aba aberta (com as edições) ou o do disco
async function textOfFile(rel) {
  const open = fileByKey(absKey(ed.root, rel));
  if (open && !open.kind && open.loaded && !open.missing && !open.binary) return open.draft;
  const data = await api("GET", "/api/files?root=" + encodeURIComponent(ed.root) + "&path=" + encodeURIComponent(rel));
  if (!data || data.type !== "file") throw new Error("isso não é um arquivo");
  if (data.binary || typeof data.content !== "string") throw new Error(rel + " é binário: não dá para comparar");
  return data.content.replace(/\r\n/g, "\n");
}

async function actCompareWith(rel) {
  const base = ed.compareSel;
  if (!base) return;
  try {
    const left = await textOfFile(base.rel);
    const right = await textOfFile(rel);
    openSpecial({ kind: "diff", title: "⇄ " + base.name + " ↔ " + rel.split("/").pop(), left, right, leftLabel: base.rel, rightLabel: rel });
  } catch (err) {
    failNotice(err);
  }
}

function chatForPath() {
  if (state.focusedView && state.views.has(state.focusedView.id)) return state.focusedView;
  for (const n of AREA_NUMBERS) {
    const v = state.views.get(state.areas[n].active);
    if (v) return v;
  }
  return null;
}

function pathForChat(view, rel) {
  const dir = view.chat.project_dir;
  return dir && normPath(dir) === normPath(ed.root) ? rel : absPathOf(rel);
}

function insertIntoComposer(view, text) {
  const input = view.els.input;
  const before = input.value.slice(0, input.selectionStart);
  const after = input.value.slice(input.selectionEnd);
  const pad = before && !/\s$/.test(before) ? " " : "";
  const add = pad + text + " ";
  input.value = before + add + after;
  const caret = (before + add).length;
  input.setSelectionRange(caret, caret);
  autosizeComposer(view);
  input.focus();
}

function actAddToChat(rel) {
  const view = chatForPath();
  if (!view) {
    notice("Não há chat aberto. Use “Adicionar arquivo a um novo chat”.", "error");
    return;
  }
  insertIntoComposer(view, pathForChat(view, rel));
  notice("Caminho de " + rel + " no campo do chat.");
}

async function actAddToNewChat(rel) {
  let n = AREA_NUMBERS.find((x) => state.areas[x].tabs.length === 0);
  if (!n) n = 1;
  const view = await newChat(n);
  if (!view) return; // teto de chats ou erro (o aviso já saiu)
  insertIntoComposer(view, pathForChat(view, rel));
}

function openList(title, message, items) {
  openSpecial({ kind: "list", title, message, items });
}

async function actRefs(rel, kind, query) {
  try {
    const q = query ? "&q=" + encodeURIComponent(query) : "";
    const data = await api("GET", "/api/files/refs?root=" + encodeURIComponent(ed.root) + "&rel=" + encodeURIComponent(rel) + q, undefined, 60000);
    const name = rel.split("/").pop();
    const items = data.results.map((r) => ({
      title: r.path + ":" + r.line, sub: r.text, tip: "Abrir " + r.path,
      onclick: () => {
        selectItem(r.path, "file");
        openFile(r.path);
      },
    }));
    const where = kind === "dir" ? "em " + (rel || "a pasta") : "na pasta do projeto";
    const msg = items.length
      ? items.length + " arquivo(s) com “" + data.query + "” " + where + (data.truncated ? " (lista cortada: a busca parou no limite)" : "") + ". Clique para abrir."
      : "Nenhum arquivo cita “" + data.query + "” " + where + ".";
    openList((kind === "dir" ? "Achar: " + data.query : "Referências: " + name), msg, items);
  } catch (err) {
    failNotice(err);
  }
}

async function actFindInFolder(rel) {
  const q = await askText({ title: "Achar nesta pasta", label: "Texto a procurar em " + (rel || "toda a pasta do projeto"), ok: "Procurar" });
  if (q) actRefs(rel, "dir", q);
}

function fmtCommitDate(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso) : d.toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
}

async function actTimeline(rel) {
  try {
    const data = await api("GET", "/api/files/history?root=" + encodeURIComponent(ed.root) + "&rel=" + encodeURIComponent(rel), undefined, 60000);
    const name = rel.split("/").pop();
    const items = data.commits.map((c) => ({
      title: c.short + " · " + c.subject, sub: c.author + " · " + fmtCommitDate(c.date), tip: "Abrir a versão desse commit e o diff com a atual",
      onclick: () => openCommitDiff(rel, c),
    }));
    const msg = data.message || data.commits.length + " commit(s) deste arquivo. Clique num commit para ver a versão dele e o diff com a atual.";
    openList("Linha do tempo: " + name, msg, items);
  } catch (err) {
    failNotice(err);
  }
}

async function openCommitDiff(rel, commit) {
  try {
    const old = await api("GET", "/api/files/at?root=" + encodeURIComponent(ed.root) + "&rel=" + encodeURIComponent(rel) + "&rev=" + encodeURIComponent(commit.rev), undefined, 60000);
    const current = await textOfFile(rel);
    openSpecial({
      kind: "diff", title: "⇄ " + rel.split("/").pop() + " @ " + commit.short, left: old.content, right: current,
      leftLabel: rel + " @ " + commit.short + " — " + commit.subject, rightLabel: rel + " (atual)",
    });
  } catch (err) {
    failNotice(err);
  }
}

function actCutCopy(rel, kind, mode) {
  ed.clip = { mode, root: ed.root, rel, kind };
  markTree();
  flashTick(treeAnchor(rel), mode === "cut" ? "✓ recortado" : "✓ copiado");
}

async function actPaste(target) {
  const clip = ed.clip;
  if (!clip) {
    notice("Nada recortado nem copiado.", "error");
    return;
  }
  if (normPath(clip.root) !== normPath(ed.root)) {
    notice("O item foi copiado de outra pasta de projeto; cole nela ou copie de novo.", "error");
    return;
  }
  const to = destDirFor(target);
  try {
    const res = await post(clip.mode === "cut" ? "move" : "copy", { rel: clip.rel, to });
    if (clip.mode === "cut") {
      remapTabs(clip.rel, res.path);
      ed.clip = null;
    }
    ed.sel = { rel: res.path, kind: clip.kind };
    await reloadTree([to]);
    notice((clip.mode === "cut" ? "Movido para " : "Copiado para ") + res.path);
  } catch (err) {
    failNotice(err);
  }
}

async function actNew(target, kind) {
  const dir = destDirFor(target);
  const name = await askText({
    title: kind === "dir" ? "Nova pasta" : "Novo arquivo",
    label: "Nome em " + (dir || "a raiz do projeto"), ok: "Criar",
  });
  if (!name) return;
  const rel = dir ? dir + "/" + name : name;
  try {
    const res = await post("new", { rel, kind });
    ed.sel = { rel: res.path, kind };
    await reloadTree([dir]);
    if (kind === "file") openFile(res.path);
  } catch (err) {
    failNotice(err);
  }
}

function actCopyPath(rel, relative) {
  copyToClipboard(relative ? (rel || ".") : absPathOf(rel), treeAnchor(rel));
}

// Renomear no próprio nome da árvore: Enter confirma, Esc (ou clicar fora) cancela.
function actRename(rel, kind) {
  const btn = treeButton(rel);
  if (!btn) return;
  const old = rel.split("/").pop();
  const input = el("input", { type: "text", class: "rename-input", value: old, spellcheck: false, "aria-label": "Novo nome de " + old });
  btn.hidden = true;
  btn.after(input);
  input.focus();
  const dot = old.lastIndexOf(".");
  input.setSelectionRange(0, kind === "file" && dot > 0 ? dot : old.length);
  let done = false;
  const back = () => {
    if (done) return;
    done = true;
    input.remove();
    btn.hidden = false;
    btn.focus();
  };
  input.addEventListener("keydown", async (ev) => {
    ev.stopPropagation();
    if (ev.key === "Escape") {
      ev.preventDefault();
      back();
    } else if (ev.key === "Enter") {
      ev.preventDefault();
      if (done) return;
      const to = input.value;
      if (to === old) {
        back();
        return;
      }
      done = true;
      input.disabled = true;
      try {
        await renameCommit(rel, kind, to, () => {
          input.remove();
          btn.hidden = false;
        });
      } catch (err) {
        failNotice(err);
        done = false;
        input.disabled = false;
        input.focus();
      }
    }
  });
  input.addEventListener("blur", back);
}

// Renomeia no servidor e arruma abas, seleção e árvore (a da árvore e a da aba usam esta). `beforeReload`: o que
// limpar da tela antes de redesenhar a árvore.
async function renameCommit(rel, kind, to, beforeReload) {
  const res = await post("rename", { rel, to });
  remapTabs(rel, res.path);
  if (beforeReload) beforeReload();
  ed.sel = { rel: res.path, kind };
  await reloadTree([parentRelOf(res.path)]);
  return res;
}

// Mostrar na árvore: abre as pastas de cima, marca o arquivo e leva a árvore até ele.
async function actShowInTree(rel) {
  ed.sel = { rel, kind: "file" };
  await reloadTree([parentRelOf(rel)]);
  const btn = treeButton(rel);
  if (btn) btn.scrollIntoView({ block: "nearest" });
}

async function actDelete(rel, kind) {
  const open = tabsUnder(rel);
  const dirty = open.filter(isDirty).map((f) => f.path);
  const what = (kind === "dir" ? "a pasta " : "o arquivo ") + "“" + rel + "”";
  let message = "Mandar " + what + " para a Lixeira do Windows? Dá para restaurar de lá.";
  if (dirty.length) message += " ATENÇÃO: há alterações não salvas em " + dirty.join(", ") + "; elas serão perdidas.";
  const answer = await askChoice({
    title: "Excluir", message,
    buttons: [{ id: "delete", label: "Excluir (Lixeira)" }, { id: "cancel", label: "Cancelar" }],
    cancel: "cancel",
  });
  if (answer !== "delete") return;
  try {
    await post("delete", { rel });
    for (const f of tabsUnder(rel)) removeTab(f);
    if (ed.sel && (ed.sel.rel === rel || ed.sel.rel.startsWith(rel + "/"))) ed.sel = null;
    if (ed.clip && ed.clip.rel === rel) ed.clip = null;
    if (ed.compareSel && (ed.compareSel.rel === rel || ed.compareSel.rel.startsWith(rel + "/"))) ed.compareSel = null;
    await reloadTree([parentRelOf(rel)]);
    notice("Na Lixeira: " + rel);
  } catch (err) {
    failNotice(err);
  }
}

// ---- o menu

const CTRL = "Ctrl+";

function treeMenuItems(target) {
  const { rel, kind } = target;
  const isMd = kind === "file" && LANG_BY_EXT[extOf(rel)] === "markdown";
  const cmp = ed.compareSel;
  const sep = { sep: true };
  const reveal = { label: "Revelar no Explorador", key: "Shift+Alt+R", run: () => actServer("reveal", rel) };
  const term = { label: "Abrir no terminal", run: () => actServer("terminal", rel) };
  const paste = { label: "Colar", key: CTRL + "V", disabled: !ed.clip || kind === "file", run: () => actPaste(target) };
  const paths = [
    { label: "Copiar caminho", key: "Shift+Alt+C", run: () => actCopyPath(rel, false) },
    { label: "Copiar caminho relativo", key: CTRL + "Shift+Alt+C", run: () => actCopyPath(rel, true) },
  ];
  const cutCopy = [
    { label: "Recortar", key: CTRL + "X", run: () => actCutCopy(rel, kind, "cut") },
    { label: "Copiar", key: CTRL + "C", run: () => actCutCopy(rel, kind, "copy") },
  ];
  const rename = { label: "Renomear…", key: "F2", run: () => actRename(rel, kind) };
  const del = { label: "Excluir", key: "Delete", run: () => actDelete(rel, kind) };
  if (kind === "root") {
    return [
      { label: "Novo arquivo", run: () => actNew(target, "file") },
      { label: "Nova pasta", run: () => actNew(target, "dir") }, sep,
      reveal, term, sep, paste, sep, ...paths, sep,
      { label: "Achar nesta pasta", run: () => actFindInFolder("") },
    ];
  }
  if (kind === "dir") {
    return [
      { label: "Novo arquivo", run: () => actNew(target, "file") },
      { label: "Nova pasta", run: () => actNew(target, "dir") }, sep,
      reveal, term, sep, ...cutCopy, paste, sep, ...paths, sep, rename, del, sep,
      { label: "Achar nesta pasta", run: () => actFindInFolder(rel) },
    ];
  }
  const items = [
    { label: "Abrir preview", key: CTRL + "Shift+V", disabled: !isMd, run: () => actPreview(rel) },
    { label: "Abrir ao lado", run: () => actSide(rel) },
    { label: "Abrir no navegador", run: () => actServer("open-browser", rel) },
    { label: "Abrir com…", run: () => actServer("open-with", rel) },
    reveal, term, sep,
    { label: "Selecionar para comparar", run: () => actCompareSelect(rel) },
  ];
  if (cmp && cmp.rel !== rel) items.push({ label: "Comparar com o selecionado (" + cmp.name + ")", run: () => actCompareWith(rel) });
  items.push(sep,
    { label: "Adicionar arquivo ao chat", run: () => actAddToChat(rel) },
    { label: "Adicionar arquivo a um novo chat", run: () => actAddToNewChat(rel) }, sep,
    { label: "Achar referências", run: () => actRefs(rel, "file") },
    { label: "Abrir linha do tempo", run: () => actTimeline(rel) }, sep,
    ...cutCopy, paste, sep, ...paths, sep, rename, del);
  return items;
}

function closeTreeMenu(refocus) {
  const m = ui.treeMenu;
  if (!m) return;
  const back = m.refocus;
  document.removeEventListener("pointerdown", m.away, true);
  window.removeEventListener("blur", m.close);
  window.removeEventListener("resize", m.close);
  ed.fe.tree.removeEventListener("scroll", m.close);
  m.root.remove();
  ui.treeMenu = null;
  if (refocus) {
    if (back) back();
    else {
      const btn = ed.sel ? treeButton(ed.sel.rel) : null;
      (btn || ed.fe.tree).focus();
    }
  }
}

// `custom` = { items, label, refocus }: o mesmo menu serve a outras listas (a aba do arquivo usa).
function openTreeMenu(x, y, target, custom) {
  closeTreeMenu(false);
  closePopup();
  closeQuota();
  closeCfg();
  const items = custom ? custom.items : treeMenuItems(target);
  const label = custom ? custom.label : "Ações do " + (target.kind === "dir" ? "pasta" : target.kind === "root" ? "projeto" : "arquivo");
  const root = el("div", { class: "ctx-menu", role: "menu", "aria-label": label });
  const buttons = [];
  for (const it of items) {
    if (it.sep) {
      root.append(el("div", { class: "ctx-sep", role: "separator" }));
      continue;
    }
    const btn = el("button", {
      type: "button", class: "ctx-item", role: "menuitem", disabled: !!it.disabled,
      onclick: () => {
        closeTreeMenu(false);
        it.run();
      },
    }, el("span", { class: "ctx-label", text: it.label }), el("span", { class: "ctx-key", text: it.key || "" }));
    buttons.push(btn);
    root.append(btn);
  }
  const m = { root, away: null, close: () => closeTreeMenu(false), refocus: custom ? custom.refocus : null };
  m.away = (ev) => {
    if (!root.contains(ev.target)) closeTreeMenu(false);
  };
  ui.treeMenu = m;
  document.body.append(root);
  // cabe na tela: encosta na borda em vez de sair dela
  root.style.maxHeight = Math.max(120, window.innerHeight - 8) + "px";
  const w = root.offsetWidth;
  const h = root.offsetHeight;
  root.style.left = Math.max(4, Math.min(x, window.innerWidth - w - 4)) + "px";
  root.style.top = Math.max(4, Math.min(y, window.innerHeight - h - 4)) + "px";
  document.addEventListener("pointerdown", m.away, true);
  window.addEventListener("blur", m.close);
  window.addEventListener("resize", m.close);
  ed.fe.tree.addEventListener("scroll", m.close);
  const enabled = buttons.filter((b) => !b.disabled);
  if (enabled.length) enabled[0].focus();
  root.addEventListener("keydown", (ev) => {
    const at = enabled.indexOf(document.activeElement);
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      closeTreeMenu(true);
    } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const next = ev.key === "ArrowDown" ? (at + 1) % enabled.length : (at - 1 + enabled.length) % enabled.length;
      enabled[next].focus();
    } else if (ev.key === "Home" || ev.key === "End") {
      ev.preventDefault();
      enabled[ev.key === "Home" ? 0 : enabled.length - 1].focus();
    } else if (ev.key === "Tab") {
      ev.preventDefault();
    }
  });
}

// ---- menu do botão direito na aba do arquivo (Story 10.5): os mesmos endpoints e ações do menu da árvore.
// Que itens aparecem e quais ficam cinza = Tabs.menuModel (testado no node); aqui só se liga cada um à ação.

function tabMenuItems(f) {
  const g = groupOf(f.key);
  const tabs = g.tabs.map(fileByKey).filter(Boolean);
  const at = tabs.indexOf(f);
  const sameRoot = !f.kind && normPath(f.root) === normPath(ed.root);
  const cmp = ed.compareSel;
  const model = Tabs.menuModel({
    special: !!f.kind, md: !f.kind && LANG_BY_EXT[extOf(f.name)] === "markdown", sameRoot, rel: f.path,
    index: at, tabs: tabs.map((t) => ({ dirty: isDirty(t) })), compare: cmp ? { rel: cmp.rel, name: cmp.name } : null,
  });
  const keep = async (ok) => { // depois de fechar as outras, a aba clicada fica à vista
    if (ok && ed.files.includes(f)) activateFile(f);
  };
  const run = {
    close: () => closeFile(f),
    closeOthers: async () => keep(await closeMany(tabs.filter((t) => t !== f))),
    closeRight: async () => keep(await closeMany(tabs.slice(at + 1))),
    closeSaved: () => { for (const t of tabs.filter((x) => !isDirty(x))) removeTab(t); }, // salvas: sem perguntar
    closeAll: () => closeMany(tabs),
    copyPath: () => copyToClipboard(absPathOf(f.path, f.root), tabAnchor(f)),
    copyRel: () => copyToClipboard(f.path, tabAnchor(f)),
    reveal: () => actServer("reveal", f.path, null, f.root),
    showInTree: () => actShowInTree(f.path),
    side: () => sideTab(f),
    preview: () => previewFile(f),
    browser: () => actServer("open-browser", f.path, null, f.root),
    cursor: () => openInEditor(f),
    rename: async () => {
      const to = await askText({ title: "Renomear", label: "Novo nome de " + f.name, value: f.name, ok: "Renomear" });
      if (!to || to === f.name) return;
      try {
        await renameCommit(f.path, "file", to);
      } catch (err) {
        failNotice(err);
      }
    },
    compareSelect: () => actCompareSelect(f.path),
    compareWith: () => actCompareWith(f.path),
    addChat: () => actAddToChat(f.path),
    addNewChat: () => actAddToNewChat(f.path),
    timeline: () => actTimeline(f.path),
  };
  const keys = { close: f.key === g.active ? CTRL + "W" : "", copyPath: "Shift+Alt+C", copyRel: CTRL + "Shift+Alt+C", reveal: "Shift+Alt+R" };
  return model.map((it) => (it.sep ? it : { label: it.label, key: keys[it.id] || "", disabled: it.disabled, run: run[it.id] }));
}

function openTabMenu(x, y, f, focusEl) {
  openTreeMenu(x, y, null, {
    items: tabMenuItems(f), label: "Ações da aba " + (f.kind ? f.title : f.name),
    refocus: () => { if (focusEl && focusEl.isConnected) focusEl.focus(); },
  });
}

// Atalhos com o item selecionado na árvore (iguais aos do menu).
function treeKeys(ev) {
  if (ev.target instanceof Element && ev.target.closest("input, textarea")) return; // renomeando: as teclas são do campo
  const key = ev.key.length === 1 ? ev.key.toLowerCase() : ev.key;
  const sel = ed.sel;
  const mod = ev.ctrlKey || ev.metaKey;
  const used = () => {
    ev.preventDefault();
    ev.stopPropagation();
  };
  if (key === "ContextMenu" || (key === "F10" && ev.shiftKey)) {
    used();
    const btn = sel ? treeButton(sel.rel) : null;
    const r = (btn || ed.fe.tree).getBoundingClientRect();
    openTreeMenu(r.left + 12, r.bottom, sel || { rel: "", kind: "root" });
    return;
  }
  if (mod && !ev.altKey && key === "v" && !ev.shiftKey) {
    used();
    actPaste(sel || { rel: "", kind: "root" });
    return;
  }
  if (!sel) return;
  if (key === "F2" && !mod && !ev.altKey) {
    used();
    actRename(sel.rel, sel.kind);
  } else if (key === "Delete" && !mod && !ev.altKey) {
    used();
    actDelete(sel.rel, sel.kind);
  } else if (mod && !ev.altKey && !ev.shiftKey && (key === "c" || key === "x")) {
    used();
    actCutCopy(sel.rel, sel.kind, key === "x" ? "cut" : "copy");
  } else if (ev.altKey && ev.shiftKey && key === "c") {
    used();
    actCopyPath(sel.rel, mod);
  } else if (ev.altKey && ev.shiftKey && !mod && key === "r") {
    used();
    actServer("reveal", sel.rel);
  } else if (mod && ev.shiftKey && !ev.altKey && key === "v" && sel.kind === "file") {
    used();
    actPreview(sel.rel);
  }
}

// ------------------------------------------------------------------ engrenagem

const settings = { model: null };

async function openSettings() {
  const dlg = document.getElementById("settings");
  let cfg;
  try {
    cfg = await api("GET", "/api/config");
  } catch (err) {
    notice("Não consegui ler a config: " + err.message, "error");
    return;
  }
  state.config = cfg;
  const ids = Object.keys(cfg.backends || {});
  const order = (cfg.order || []).filter((id) => ids.includes(id));
  const rest = ids.filter((id) => !order.includes(id));
  settings.model = { cfg, order, rest, orig: order.slice() };
  document.getElementById("set-max-open").value = String(typeof cfg.max_open_chats === "number" ? cfg.max_open_chats : state.maxOpen);
  document.getElementById("settings-error").hidden = true;
  renderSettingsRows();
  if (!dlg.open) dlg.showModal();
}

function renderSettingsRows() {
  const m = settings.model;
  const body = document.getElementById("settings-body");
  // Guarda o que já foi digitado antes de redesenhar.
  const typed = m.typed || (m.typed = {});
  for (const row of body.querySelectorAll("tr[data-id]")) {
    const id = row.dataset.id;
    typed[id] = typed[id] || {};
    typed[id].enabled = row.querySelector(".s-enabled").checked;
    for (const field of ["daily_tokens", "daily_requests", "max_output_tokens"]) {
      typed[id][field] = row.querySelector(".s-" + field).value;
    }
  }
  clear(body);
  const rows = [...m.order.map((id) => ({ id, inOrder: true })), ...m.rest.map((id) => ({ id, inOrder: false }))];
  rows.forEach((item) => {
    const id = item.id;
    const cfg = m.cfg.backends[id] || {};
    const t = typed[id] || {};
    const enabled = el("input", { type: "checkbox", class: "s-enabled", checked: t.enabled !== undefined ? t.enabled : cfg.enabled !== false, "aria-label": "Ligar " + id });
    const inOrder = el("input", { type: "checkbox", class: "s-inorder", checked: item.inOrder, "aria-label": id + " no fallback" });
    inOrder.addEventListener("change", () => {
      if (inOrder.checked) {
        m.rest = m.rest.filter((x) => x !== id);
        m.order.push(id);
      } else {
        m.order = m.order.filter((x) => x !== id);
        m.rest.unshift(id);
      }
      renderSettingsRows();
    });
    const pos = m.order.indexOf(id);
    const up = el("button", { type: "button", text: "subir", disabled: !item.inOrder || pos <= 0, "aria-label": "Subir " + id });
    const down = el("button", { type: "button", text: "descer", disabled: !item.inOrder || pos < 0 || pos >= m.order.length - 1, "aria-label": "Descer " + id });
    up.addEventListener("click", () => { swapOrder(pos, pos - 1); });
    down.addEventListener("click", () => { swapOrder(pos, pos + 1); });
    const cap = (field) => el("input", {
      type: "number", min: "1", step: "1", class: "s-" + field, "aria-label": id + " " + field,
      placeholder: typeof cfg[field] === "number" ? String(cfg[field]) : "sem teto",
      value: t[field] !== undefined ? t[field] : "",
    });
    const name = el("th", { scope: "row" }, id, cfg.paid ? el("span", { class: "badge-paid", text: "pago" }) : null,
      el("span", { class: "badge-paid", text: cfg.kind === "cli" ? " CLI" : "" }));
    body.append(el("tr", { "data-id": id },
      name, el("td", null, enabled), el("td", null, inOrder), el("td", null, up, " ", down),
      el("td", null, cap("daily_tokens")), el("td", null, cap("daily_requests")), el("td", null, cap("max_output_tokens"))));
  });
}

function swapOrder(a, b) {
  const m = settings.model;
  if (a < 0 || b < 0 || a >= m.order.length || b >= m.order.length) return;
  [m.order[a], m.order[b]] = [m.order[b], m.order[a]];
  renderSettingsRows();
}

async function saveSettings() {
  const m = settings.model;
  const errBox = document.getElementById("settings-error");
  errBox.hidden = true;
  renderSettingsRows(); // junta o que está digitado em m.typed
  const body = {};
  const maxOpenRaw = document.getElementById("set-max-open").value.trim();
  const maxOpen = Number(maxOpenRaw);
  if (!Number.isInteger(maxOpen) || maxOpen < 1 || maxOpen > 20) {
    errBox.textContent = "Chats abertos: use um número inteiro de 1 a 20.";
    errBox.hidden = false;
    return;
  }
  if (maxOpen !== state.maxOpen) body.max_open_chats = maxOpen;
  if (m.order.join("|") !== m.orig.join("|")) body.order = m.order.slice();
  const backends = {};
  for (const [id, t] of Object.entries(m.typed || {})) {
    const cfg = m.cfg.backends[id] || {};
    const fields = {};
    if (t.enabled !== undefined && t.enabled !== (cfg.enabled !== false)) fields.enabled = t.enabled;
    for (const field of ["daily_tokens", "daily_requests", "max_output_tokens"]) {
      const raw = String(t[field] === undefined ? "" : t[field]).trim();
      if (!raw) continue;
      const n = Number(raw);
      if (!Number.isInteger(n) || n < 1) {
        errBox.textContent = id + ": " + field + " deve ser um inteiro maior que 0.";
        errBox.hidden = false;
        return;
      }
      if (n !== cfg[field]) fields[field] = n;
    }
    if (Object.keys(fields).length) backends[id] = fields;
  }
  if (Object.keys(backends).length) body.backends = backends;
  if (!Object.keys(body).length) {
    document.getElementById("settings").close();
    notice("Nada mudou.");
    return;
  }
  try {
    state.config = await api("PUT", "/api/config", body);
  } catch (err) {
    errBox.textContent = "Não salvou: " + err.message;
    errBox.hidden = false;
    return;
  }
  state.maxOpen = typeof state.config.max_open_chats === "number" ? state.config.max_open_chats : state.maxOpen;
  document.getElementById("settings").close();
  for (const view of state.views.values()) renderBackends(view);
  renderOpenCount();
  notice("Gravado em config/local.json." + (openCount() > state.maxOpen ? " Há mais chats abertos que o novo teto; feche abas para abrir outros." : ""));
  refreshStatus();
}

// ------------------------------------------------------------------ inicio

function abortAll() {
  for (const view of state.views.values()) {
    if (view.running && view.ctl) {
      view.closing = true;
      view.ctl.abort();
    }
  }
}

async function restoreLayout() {
  const saved = loadLayout();
  const plan = { 1: [], 2: [], 3: [] };
  const active = {};
  if (saved) {
    const seen = new Set();
    for (const n of AREA_NUMBERS) {
      const a = saved.areas[n];
      if (!a || !Array.isArray(a.tabs)) continue;
      for (const id of a.tabs) {
        if (typeof id === "string" && !seen.has(id)) {
          seen.add(id);
          plan[n].push(id);
        }
      }
      active[n] = a.active;
    }
    if (saved.files) {
      ed.follow = saved.files.follow !== false;
      ed.fe.followBox.checked = ed.follow;
      if (typeof saved.files.root === "string" && saved.files.root) {
        ed.root = saved.files.root;
        ed.fe.rootInput.value = ed.root;
      }
    }
  } else {
    try {
      const list = (await api("GET", "/api/chats")).chats || [];
      for (const c of list) {
        if ([1, 2, 3].includes(c.pane) && openCount() + plan[1].length + plan[2].length + plan[3].length < state.maxOpen) {
          plan[c.pane].push(c.id);
        }
      }
    } catch (err) {
      notice("Não consegui listar os chats: " + err.message, "error");
    }
  }
  for (const n of AREA_NUMBERS) {
    for (const id of plan[n]) {
      let chat;
      try {
        chat = await api("GET", "/api/chats/" + id);
      } catch (err) {
        continue; // sumiu (apagado em outro lugar): a aba some do layout
      }
      createView(chat);
      state.areas[n].tabs.push(id);
    }
    const wanted = active[n];
    state.areas[n].active = state.areas[n].tabs.includes(wanted) ? wanted : (state.areas[n].tabs[0] || null);
    const view = state.views.get(state.areas[n].active);
    if (view) {
      view.unread = null;
      markSeen(view.id);
    }
    for (const id of state.areas[n].tabs) initUnread(state.views.get(id), id === state.areas[n].active);
  }
  renderAllTabs();
  saveLayout();
  if (ed.root) {
    buildTree();
    ed.fe.rootInput.title = ed.root;
    showPathEnd();
    restoreTabsForRoot(ed.root);
  }
}

async function init() {
  ui.grid = document.getElementById("grid");
  ui.grid.append(...AREA_NUMBERS.map(buildArea));
  ui.readerArea = buildReaderArea();
  ui.filesArea = buildFilesArea();
  ui.grid.append(ui.readerArea, ui.filesArea);
  placeAreas();
  startDiskWatch();
  document.addEventListener("keydown", readerKeys);

  document.getElementById("notice-close").addEventListener("click", () => { document.getElementById("notice").hidden = true; });
  document.getElementById("settings-save").addEventListener("click", saveSettings);
  document.getElementById("settings-cancel").addEventListener("click", () => document.getElementById("settings").close());
  document.getElementById("settings-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    saveSettings();
  });
  window.addEventListener("beforeunload", abortAll);
  window.addEventListener("pagehide", abortAll);
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") { closePopup(); closeQuota(); closeCfg(); closeTreeMenu(true); } });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && (!state.statusReadAt || Date.now() / 1000 - state.statusReadAt > 60)) {
      refreshStatus();
    }
  });

  loadRecentDirs();
  renderQuota();
  try {
    state.config = await api("GET", "/api/config");
  } catch (err) {
    notice("Servidor não respondeu (" + err.message + "). Confira se `python -m cockpit serve` está rodando e recarregue.", "error", 600000);
    return;
  }
  state.maxOpen = typeof state.config.max_open_chats === "number" ? state.config.max_open_chats : 5;
  renderOpenCount();
  await loadModels();
  await refreshLastPicked();
  await restoreLayout();
  await refreshStatus();
  await refreshMemoryGlobal();
  setInterval(async () => {
    if (document.hidden) return;
    await refreshStatus();
    await refreshMemoryGlobal();
  }, STATUS_EVERY_MS);
}

init();

})();
