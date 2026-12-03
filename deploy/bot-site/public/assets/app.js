// bot.xosting.net — Telegram webhook manager.
// The bot token only ever goes from this page straight to https://api.telegram.org
// (CSP connect-src allows nothing else). It is never sent to bot.xosting.net, never put
// in the page URL and never logged. It is stored only if the user ticks "remember".
import { STRINGS, FIELDS, ERRORS, ERROR_RULES, UPDATE_TYPES, NOT_DEFAULT } from "./i18n.js";

const API = "https://api.telegram.org/bot";
const TOKEN_RE = /^(\d{5,15}):[A-Za-z0-9_-]{35}$/;
const SECRET_RE = /^[A-Za-z0-9_-]{1,256}$/;
const PORTS = new Set(["", "443", "80", "88", "8443"]);
const LS_TOKEN = "xb.token", LS_LANG = "xb.lang", LS_THEME = "xb.theme";
const TIMEOUT_MS = 30000;

const $ = (id) => document.getElementById(id);
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* storage disabled */ } },
  del(k) { try { localStorage.removeItem(k); } catch { /* storage disabled */ } },
};

let lang = ["uz", "ru", "en"].includes(store.get(LS_LANG)) ? store.get(LS_LANG) : "uz";
const last = {}; // panel -> {render: () => void}, re-run on language change

// ------------------------------------------------------------------ i18n
function t(key, vars) {
  let s = STRINGS[lang][key] ?? STRINGS.uz[key] ?? key;
  if (vars) for (const [k, v] of Object.entries(vars)) s = s.replaceAll(`{${k}}`, String(v));
  return s;
}
function applyLang() {
  document.documentElement.lang = lang;
  document.title = t("doc.title");
  for (const n of document.querySelectorAll("[data-i18n]")) n.textContent = t(n.dataset.i18n);
  for (const n of document.querySelectorAll("[data-i18n-aria]")) n.setAttribute("aria-label", t(n.dataset.i18nAria));
  for (const b of document.querySelectorAll("[data-lang]")) b.setAttribute("aria-pressed", String(b.dataset.lang === lang));
  updateTokenHint();
  updateTokenToggle();
  updateUpModeHint();
  for (const p of Object.values(last)) p.render();
}

// ------------------------------------------------------------------ DOM helper (no innerHTML)
function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) n.append(c instanceof Node ? c : String(c));
  return n;
}

function toast(msg, bad) {
  const n = $("toast");
  n.textContent = msg;
  n.classList.toggle("bad", !!bad);
  n.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { n.hidden = true; }, 2200);
}
// The Clipboard API is missing or refused in some in-app browsers (Telegram's own included)
// and on plain HTTP; the old selection + execCommand route still works there.
function legacyCopy(s) {
  const ta = document.createElement("textarea");
  ta.value = s;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed"; ta.style.top = "0"; ta.style.left = "0"; ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select(); ta.setSelectionRange(0, s.length);
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}
async function copyText(s) {
  let ok = false;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try { await navigator.clipboard.writeText(s); ok = true; } catch { ok = false; }
  }
  if (!ok) ok = legacyCopy(s);
  toast(t(ok ? "copied" : "copyFail"), !ok);
}

// ------------------------------------------------------------------ theme + language
$("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  document.querySelector('meta[name="theme-color"]').setAttribute("content", next === "light" ? "#f4f6fb" : "#0f1420");
  store.set(LS_THEME, next);
});
for (const b of document.querySelectorAll("[data-lang]")) {
  b.addEventListener("click", () => { lang = b.dataset.lang; store.set(LS_LANG, lang); applyLang(); });
}

// ------------------------------------------------------------------ token
const tokenInput = $("token");
function normToken(v) {
  v = (v || "").trim();
  if (/^bot\d/i.test(v)) v = v.slice(3); // pasted with the "bot" prefix from an API URL
  return v;
}
function token() { return normToken(tokenInput.value); }
function updateTokenHint() {
  const v = token(), h = $("tokenHint"), m = TOKEN_RE.exec(v);
  if (!v) { h.dataset.state = "idle"; h.textContent = t("token.empty"); }
  else if (m) { h.dataset.state = "ok"; h.textContent = t("token.ok", { id: m[1] }); }
  else { h.dataset.state = "bad"; h.textContent = t("token.bad"); }
  tokenInput.setAttribute("aria-invalid", String(!!v && !m));
}
function updateTokenToggle() {
  const shown = tokenInput.type === "text";
  const b = $("tokenToggle");
  b.setAttribute("aria-pressed", String(shown));
  b.setAttribute("aria-label", t(shown ? "token.hide" : "token.show"));
  b.title = t(shown ? "token.hide" : "token.show");
}
$("tokenToggle").addEventListener("click", () => {
  tokenInput.type = tokenInput.type === "password" ? "text" : "password";
  updateTokenToggle();
});
tokenInput.addEventListener("input", () => {
  updateTokenHint();
  if ($("remember").checked) {
    if (TOKEN_RE.test(token())) store.set(LS_TOKEN, token()); else store.del(LS_TOKEN);
  }
});
$("remember").addEventListener("change", (e) => {
  if (e.target.checked && TOKEN_RE.test(token())) store.set(LS_TOKEN, token());
  if (!e.target.checked) store.del(LS_TOKEN);
  $("forget").hidden = !e.target.checked;
});
$("forget").addEventListener("click", () => {
  store.del(LS_TOKEN);
  $("remember").checked = false;
  $("forget").hidden = true;
  tokenInput.value = "";
  updateTokenHint();
  toast(t("token.forgotten"));
});
(function restoreToken() {
  const saved = store.get(LS_TOKEN);
  if (saved && TOKEN_RE.test(saved)) {
    tokenInput.value = saved;
    $("remember").checked = true;
    $("forget").hidden = false;
  } else if (saved) store.del(LS_TOKEN);
})();

// ------------------------------------------------------------------ tabs
const tabs = [...document.querySelectorAll('[role="tab"]')];
function selectTab(tab, focus) {
  for (const x of tabs) {
    const on = x === tab;
    x.setAttribute("aria-selected", String(on));
    x.tabIndex = on ? 0 : -1;
    $(x.getAttribute("aria-controls")).hidden = !on;
  }
  if (focus) tab.focus();
}
tabs.forEach((tab, i) => {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (e) => {
    const d = { ArrowRight: 1, ArrowLeft: -1, Home: -i, End: tabs.length - 1 - i }[e.key];
    if (d === undefined) return;
    e.preventDefault();
    selectTab(tabs[(i + d + tabs.length) % tabs.length], true);
  });
});

// ------------------------------------------------------------------ Telegram call
class NetError extends Error {}
async function callApi(method, body) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
  let res;
  try {
    // POST with FormData (or nothing) is a CORS "simple request"; Telegram answers with
    // Access-Control-Allow-Origin: *. No cookies, no referrer.
    res = await fetch(API + token() + "/" + method, {
      method: "POST", body: body || undefined, mode: "cors", credentials: "omit",
      cache: "no-store", referrerPolicy: "no-referrer", redirect: "error", signal: ctrl.signal,
    });
  } catch (e) {
    throw new NetError(e && e.name === "AbortError" ? "timeout" : "network");
  } finally { clearTimeout(timer); }
  const text = await res.text();
  let json;
  try { json = JSON.parse(text); }
  catch { json = { ok: false, error_code: res.status, description: `HTTP ${res.status}` }; }
  return json;
}

function requireToken() {
  if (TOKEN_RE.test(token())) return true;
  updateTokenHint();
  tokenInput.focus();
  toast(t("token.need"), true);
  return false;
}

// Runs a call with the button busy and renders the result into box via render(json).
async function run(button, box, method, body, render) {
  if (!requireToken()) return;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  box.hidden = false;
  box.replaceChildren(el("p", { class: "loading", text: t("r.loading") }));
  let json;
  try { json = await callApi(method, body); }
  catch (e) {
    json = null;
    const key = e instanceof NetError && e.message === "timeout" ? "r.timeout" : "r.network";
    last[box.id] = { render: () => box.replaceChildren(banner(false, t(key))) };
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
  if (json) last[box.id] = { render: () => box.replaceChildren(...render(json)) };
  last[box.id].render();
}

// ------------------------------------------------------------------ rendering
function banner(ok, text, code) {
  return el("div", { class: "banner " + (ok ? "ok" : "bad"), role: ok ? "status" : "alert" },
    el("strong", { text: ok ? t("r.ok") : t("r.err", { code: code ?? "" }).trim() }),
    text ? el("span", { text }) : null);
}

function explain(message, scope) {
  const rule = ERROR_RULES.find((r) => r.re.test(message) && (!r.only || r.only === scope));
  if (!rule) return null;
  const [what, fix] = ERRORS[lang][rule.key];
  return el("div", { class: "explain" },
    el("p", { class: "explain-what", text: what }),
    el("p", { class: "explain-fix" }, el("b", { text: t("info.howFix") + ": " }), fix));
}

function apiError(json) {
  const parts = [banner(false, json.description || "", json.error_code)];
  const ex = explain(json.description || "", "api");
  if (ex) parts.push(ex);
  if (json.parameters && json.parameters.retry_after) parts.push(el("p", { class: "muted", text: `retry_after: ${json.parameters.retry_after}s` }));
  parts.push(rawBlock(json));
  return parts;
}

function rawBlock(json) {
  const s = JSON.stringify(json, null, 2);
  return el("details", { class: "raw" },
    el("summary", {}, el("span", { text: t("r.raw") })),
    el("div", { class: "raw-tools" },
      el("button", { type: "button", class: "btn small", text: t("r.copyJson"), onclick: () => copyText(s) })),
    el("pre", {}, el("code", { text: s })));
}

function fmtBool(v) {
  return el("span", { class: "pill " + (v ? "yes" : "no"), text: v ? t("yes") : t("no") });
}
function chips(arr) {
  if (!arr.length) return el("span", { class: "muted", text: "[ ]" });
  return el("span", { class: "chips" }, arr.map((x) => el("span", { class: "chip", text: String(x) })));
}
function pad(n) { return String(n).padStart(2, "0"); }
function tashkent(unix) {
  // Asia/Tashkent is UTC+5 with no DST; formatted with Intl so the zone stays authoritative.
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Tashkent", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(unix * 1000)).map((p) => [p.type, p.value]));
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
}
function ago(unix) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - unix));
  if (s < 10) return t("ago.now");
  if (s < 60) return t("ago.s", { n: s });
  if (s < 3600) return t("ago.m", { n: Math.floor(s / 60) });
  if (s < 86400) return t("ago.h", { n: Math.floor(s / 3600) });
  return t("ago.d", { n: Math.floor(s / 86400) });
}
function dateVal(unix) {
  return el("span", { class: "date" },
    el("time", { datetime: new Date(unix * 1000).toISOString(), text: tashkent(unix) }),
    el("span", { class: "muted", text: ` UTC+5 · ${ago(unix)}` }));
}

function fieldLabel(k) {
  const lbl = FIELDS[lang][k];
  return lbl
    ? [el("span", { text: lbl }), el("code", { class: "key", text: k })]
    : [el("span", { class: "muted", text: t("unknownField") }), el("code", { class: "key", text: k })];
}

function genericValue(k, v) {
  if (typeof v === "boolean") return fmtBool(v);
  if (Array.isArray(v)) return chips(v);
  if (v === null || v === undefined || v === "") return el("span", { class: "muted", text: t("none") });
  if (typeof v === "object") return el("code", { class: "wrap", text: JSON.stringify(v) });
  return el("span", { class: "wrap", text: String(v) });
}

function table(obj, order, valueFor, rowClass) {
  const keys = [...order.filter((k) => k in obj), ...Object.keys(obj).filter((k) => !order.includes(k))];
  return el("dl", { class: "kv" }, keys.map((k) =>
    el("div", { class: "kv-row " + (rowClass?.(k) || "") },
      el("dt", {}, fieldLabel(k)),
      el("dd", {}, valueFor(k, obj[k])))));
}

// getMe
const ME_ORDER = ["id", "is_bot", "first_name", "last_name", "username", "active_usernames", "language_code",
  "can_join_groups", "can_read_all_group_messages", "supports_inline_queries", "inline_query_placeholder",
  "needs_inline_query_location", "supports_guest_queries", "can_connect_to_business", "has_main_web_app",
  "has_topics_enabled", "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
  "supports_join_request_queries", "is_premium", "added_to_attachment_menu"];
function renderMe(json) {
  if (!json.ok) return apiError(json);
  const r = json.result || {};
  const head = el("div", { class: "bot-head" },
    el("div", { class: "avatar", "aria-hidden": "true", text: (r.first_name || "?").trim().charAt(0).toUpperCase() }),
    el("div", {},
      el("p", { class: "bot-name", text: [r.first_name, r.last_name].filter(Boolean).join(" ") }),
      r.username ? el("a", { href: "https://t.me/" + encodeURIComponent(r.username), rel: "noopener noreferrer", target: "_blank", text: "@" + r.username }) : null));
  const value = (k, v) => {
    if (k === "id") return el("span", { class: "with-copy" }, el("code", { text: String(v) }),
      el("button", { type: "button", class: "btn small", text: t("copy"), onclick: () => copyText(String(v)) }));
    if (k === "username" && v) return el("a", { href: "https://t.me/" + encodeURIComponent(v), rel: "noopener noreferrer", target: "_blank", text: "@" + v });
    return genericValue(k, v);
  };
  return [banner(true), head, table(r, ME_ORDER, value), rawBlock(json)];
}

// getWebhookInfo
const INFO_ORDER = ["url", "has_custom_certificate", "pending_update_count", "ip_address", "max_connections",
  "allowed_updates", "last_error_date", "last_error_message", "last_synchronization_error_date"];
function renderInfo(json) {
  if (!json.ok) return apiError(json);
  const r = json.result || {};
  const now = Date.now() / 1000;
  const out = [banner(true)];
  if (!r.url) out.push(el("p", { class: "notice", text: t("info.noWebhook") }));

  if (r.last_error_message) {
    const box = el("div", { class: "alert-box" },
      el("p", { class: "alert-title" }, el("span", { text: t("info.lastError") }),
        r.last_error_date ? el("span", { class: "muted", text: " · " + tashkent(r.last_error_date) + " (" + ago(r.last_error_date) + ")" }) : null),
      el("p", { class: "alert-msg" }, el("code", { text: r.last_error_message })));
    const ex = explain(r.last_error_message, "webhook");
    if (ex) box.append(ex);
    if (r.last_error_date && now - r.last_error_date > 3600 && !r.pending_update_count) {
      box.append(el("p", { class: "muted small", text: t("info.oldError", { ago: ago(r.last_error_date) }) }));
    }
    out.push(box);
  } else if (r.url) {
    out.push(el("p", { class: "notice ok", text: t("info.healthy") }));
  }
  if (r.last_synchronization_error_date) {
    out.push(el("div", { class: "alert-box warn" },
      el("p", { class: "alert-title" }, el("span", { text: t("info.syncError") }),
        el("span", { class: "muted", text: " · " + tashkent(r.last_synchronization_error_date) + " (" + ago(r.last_synchronization_error_date) + ")" })),
      el("p", { class: "small", text: t("info.syncErrorText") })));
  }
  const pending = r.pending_update_count || 0;
  const recentErr = r.last_error_date && now - r.last_error_date < 3600;
  if (r.url && pending > 0 && (recentErr || pending >= 50)) {
    out.push(el("p", { class: "notice warn", text: t("info.pendingWarn", { n: pending }) }));
  }

  const value = (k, v) => {
    if (k === "last_error_date" || k === "last_synchronization_error_date") return dateVal(v);
    if (k === "last_error_message") return el("code", { class: "wrap err", text: v });
    if (k === "url") return v
      ? el("span", { class: "with-copy" }, el("code", { class: "wrap", text: v }),
          el("button", { type: "button", class: "btn small", text: t("copy"), onclick: () => copyText(v) }))
      : el("span", { class: "muted", text: t("none") });
    if (k === "pending_update_count") return el("span", { class: "num" + (v > 0 ? " warn" : ""), text: String(v) });
    return genericValue(k, v);
  };
  const hl = (k) => (k === "last_error_message" || k === "last_error_date" || k === "last_synchronization_error_date") ? "hl" : "";
  out.push(table(r, INFO_ORDER, value, hl), rawBlock(json));
  return out;
}

function renderBool(okKey) {
  return (json) => json.ok ? [banner(true, t(okKey)), rawBlock(json)] : apiError(json);
}

$("meBtn").addEventListener("click", (e) => run(e.currentTarget, $("meResult"), "getMe", null, renderMe));
$("infoBtn").addEventListener("click", (e) => run(e.currentTarget, $("infoResult"), "getWebhookInfo", null, renderInfo));

// ------------------------------------------------------------------ setWebhook form
const grid = $("upGrid");
for (const u of UPDATE_TYPES) {
  grid.append(el("label", { class: "check up" },
    el("input", { type: "checkbox", value: u, checked: !NOT_DEFAULT.has(u) }),
    el("code", { text: u + (NOT_DEFAULT.has(u) ? " *" : "") })));
}
const upBoxes = () => [...grid.querySelectorAll("input")];
const upMode = () => document.querySelector('input[name="upMode"]:checked').value;
function updateUpModeHint() {
  const m = upMode();
  $("upModeHint").textContent = t({ keep: "set.upKeepHint", default: "set.upDefaultHint", custom: "set.upCustomHint" }[m]);
  $("upCustom").hidden = m !== "custom";
}
for (const r of document.querySelectorAll('input[name="upMode"]')) r.addEventListener("change", updateUpModeHint);
$("upAll").addEventListener("click", () => upBoxes().forEach((b) => { b.checked = true; }));
$("upNone").addEventListener("click", () => upBoxes().forEach((b) => { b.checked = false; }));
$("upStd").addEventListener("click", () => upBoxes().forEach((b) => { b.checked = !NOT_DEFAULT.has(b.value); }));

$("genSecret").addEventListener("click", () => {
  const abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"; // 64 = no modulo bias
  const bytes = crypto.getRandomValues(new Uint8Array(48));
  $("whSecret").value = Array.from(bytes, (b) => abc[b & 63]).join("");
  $("whSecret").dispatchEvent(new Event("input"));
});
$("copySecret").addEventListener("click", () => { if ($("whSecret").value) copyText($("whSecret").value); });

const certInput = $("whCert");
certInput.addEventListener("change", () => { $("certClear").hidden = !certInput.files.length; });
$("certClear").addEventListener("click", () => { certInput.value = ""; $("certClear").hidden = true; });

function validUrl(v) {
  if (!v) return t("v.urlEmpty");
  if (v.length > 2048) return t("v.urlLong");
  let u;
  try { u = new URL(v); } catch { return t("v.urlBad"); }
  if (u.protocol !== "https:") return t("v.urlHttps");
  if (!u.hostname) return t("v.urlBad");
  if (u.username || u.password) return t("v.urlCreds");
  if (u.hash || v.includes("#")) return t("v.urlFrag");
  if (!PORTS.has(u.port)) return t("v.urlPort", { port: u.port });
  return null;
}
function validIp(v) {
  const v4 = /^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$/;
  if (v4.test(v)) return true;
  if (!v.includes(":") || !/^[0-9A-Fa-f:.]+$/.test(v)) return false;
  try { return new URL(`http://[${v}]/`).hostname.length > 2; } catch { return false; }
}

async function readCert(file) {
  if (file.size > 65536) return { err: t("v.certSize") };
  const text = await file.text();
  if (/PRIVATE KEY/.test(text)) return { err: t("v.certKey") };
  if (!/-----BEGIN CERTIFICATE-----/.test(text)) return { err: t("v.certPem") };
  return { blob: new Blob([text], { type: "application/x-pem-file" }) };
}

const fieldError = (id, msg) => {
  const n = $(id);
  if (msg) n.setAttribute("aria-invalid", "true"); else n.removeAttribute("aria-invalid");
};

$("setForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!requireToken()) return;
  const errs = [];
  const url = $("whUrl").value.trim();
  const secret = $("whSecret").value.trim();
  const max = $("whMax").value.trim();
  const ip = $("whIp").value.trim();

  const ue = validUrl(url); fieldError("whUrl", ue); if (ue) errs.push(ue);
  const se = secret && !SECRET_RE.test(secret) ? t("v.secret") : null; fieldError("whSecret", se); if (se) errs.push(se);
  const me = max && !(/^\d+$/.test(max) && +max >= 1 && +max <= 100) ? t("v.max") : null; fieldError("whMax", me); if (me) errs.push(me);
  const ie = ip && !validIp(ip) ? t("v.ip") : null; fieldError("whIp", ie); if (ie) errs.push(ie);
  const mode = upMode();
  const chosen = upBoxes().filter((b) => b.checked).map((b) => b.value);
  if (mode === "custom" && !chosen.length) errs.push(t("v.updates"));
  let cert = null;
  if (certInput.files.length) {
    const c = await readCert(certInput.files[0]);
    fieldError("whCert", c.err);
    if (c.err) errs.push(c.err); else cert = c.blob;
  } else fieldError("whCert", null);

  const box = $("setErrors");
  if (errs.length) {
    box.replaceChildren(el("ul", {}, errs.map((m) => el("li", { text: m }))));
    box.hidden = false;
    return;
  }
  box.hidden = true;

  const fd = new FormData();
  fd.append("url", url);
  if (secret) fd.append("secret_token", secret);
  if (max) fd.append("max_connections", String(+max));
  if (ip) fd.append("ip_address", ip);
  if (mode === "default") fd.append("allowed_updates", "[]");
  if (mode === "custom") fd.append("allowed_updates", JSON.stringify(chosen));
  if ($("whDrop").checked) fd.append("drop_pending_updates", "true");
  if (cert) fd.append("certificate", cert, "certificate.pem");
  run($("setBtn"), $("setResult"), "setWebhook", fd, renderBool("set.ok"));
});

$("delBtn").addEventListener("click", (e) => {
  if (!requireToken()) return;
  if (!window.confirm(t("del.confirm"))) return;
  const fd = new FormData();
  if ($("delDrop").checked) fd.append("drop_pending_updates", "true");
  run(e.currentTarget, $("delResult"), "deleteWebhook", fd, renderBool("del.ok"));
});

$("year").textContent = String(new Date().getFullYear());
applyLang();
