#!/usr/bin/env bash
# End-to-end test of https://bot.xosting.net with a real test bot, in headless Chromium.
#   deploy/tests/bot-site-e2e.sh [token-file]      (default /root/test-bot-token.txt, mode 600)
# The token is read from the file inside the container and is never printed. The bot's
# webhook is deleted at the end (use a test bot that does not need one).
# Checks: no console/CSP errors; the token goes only to api.telegram.org; token format,
# show/hide, remember/forget; getMe; setWebhook with every option (secret, max_connections,
# ip_address, allowed_updates, drop_pending_updates, self-signed certificate); validation;
# API error explanation; getWebhookInfo incl. Tashkent time and highlighted errors (mocked
# delivery error); deleteWebhook; copy JSON; UZ/RU/EN; dark/light; mobile. Screenshots go
# to $OUT (default: a temp dir, printed at the end).
set -Eeuo pipefail
TOKEN_FILE="${1:-/root/test-bot-token.txt}"
SITE="${SITE:-https://bot.xosting.net}"
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
[ -r "$TOKEN_FILE" ] || { echo "cannot read $TOKEN_FILE" >&2; exit 2; }

WORK="$(mktemp -d)"; chmod 755 "$WORK"
OUT="${OUT:-$WORK/shots}"; mkdir -p "$OUT"; chmod 777 "$OUT"
trap 'rm -rf "$WORK/node_modules" "$WORK/certs"' EXIT

# Self-signed certificate (public part uploaded) and a private key file that must be refused.
mkdir -p "$WORK/certs"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=bot.xosting.net" \
  -keyout "$WORK/certs/key.pem" -out "$WORK/certs/cert.pem" >/dev/null 2>&1
chmod 644 "$WORK/certs/"*.pem

cat > "$WORK/ui.mjs" <<'JS'
import { chromium, firefox, webkit, devices } from "playwright";
import fs from "node:fs";
const SITE = process.env.SITE;
const TOKEN = fs.readFileSync("/secret/token", "utf8").trim();
const OUT = "/out";
let pass = 0, fail = 0;
const ok = (m) => { pass++; console.log("  \x1b[32mPASS\x1b[0m " + m); };
const bad = (m) => { fail++; console.log("  \x1b[31mFAIL\x1b[0m " + m); };
const check = (name, cond, extra = "") => (cond ? ok(name) : bad(name + (extra ? ": " + extra : "")));
const scrub = (s) => String(s).split(TOKEN).join("<TOKEN>");

const ENGINE = process.env.BROWSER || "chromium";
const browser = await ({ chromium, firefox, webkit }[ENGINE]).launch();
console.log("browser: " + ENGINE);

async function newPage(opts = {}) {
  // Clipboard permissions exist only in Chromium; the page must copy without them elsewhere.
  const perms = ENGINE === "chromium" ? { permissions: ["clipboard-read", "clipboard-write"] } : {};
  const ctx = await browser.newContext({ ...opts, ...perms });
  const page = await ctx.newPage();
  page.problems = [];
  // Non-2xx answers from Telegram (expected in the error tests) log "Failed to load resource";
  // anything else, including CSP violations, is a problem.
  page.on("console", (m) => { if (m.type() === "error" && !/^Failed to load resource: the server responded/.test(m.text())) page.problems.push("console: " + scrub(m.text())); });
  page.on("pageerror", (e) => page.problems.push("pageerror: " + scrub(e.message)));
  page.on("request", (r) => {
    const u = new URL(r.url());
    const leaks = r.url().includes(TOKEN) || (r.postData() || "").includes(TOKEN)
      || Object.values(r.headers()).some((v) => v.includes(TOKEN));
    if (leaks && u.origin !== "https://api.telegram.org") page.problems.push("TOKEN LEAK to " + u.origin);
    if (!["https://api.telegram.org", new URL(SITE).origin].includes(u.origin)) page.problems.push("foreign request " + u.origin);
  });
  page.on("dialog", (d) => d.accept());
  // Empty the result box before each action, so a check never reads the previous result.
  const boxes = { "#setBtn": "setResult", "#meBtn": "meResult", "#infoBtn": "infoResult", "#delBtn": "delResult" };
  const click = page.click.bind(page);
  page.click = async (sel, o) => {
    if (boxes[sel]) await page.evaluate((id) => document.getElementById(id).replaceChildren(), boxes[sel]);
    return click(sel, o);
  };
  await page.goto(SITE, { waitUntil: "networkidle" });
  return { ctx, page };
}
const text = (page, sel) => page.locator(sel).innerText();
async function tab(page, id) { await page.click("#tab-" + id); }
const pause = () => new Promise((r) => setTimeout(r, 1500)); // setWebhook is limited to ~1/s per bot
async function waitResult(page, box) {
  await page.locator(`#${box} .banner, #${box} .result-done`).first().waitFor({ timeout: 35000 });
  return page.locator(`#${box}`);
}
async function api(method, params = {}) {
  const r = await fetch(`https://api.telegram.org/bot${TOKEN}/${method}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(params) });
  return r.json();
}

console.log("== page load, defaults, security");
let { ctx, page } = await newPage({ viewport: { width: 1280, height: 900 }, colorScheme: "dark" });
check("default language is Uzbek", (await page.locator("html").getAttribute("lang")) === "uz");
check("privacy notice says the token is not sent to our server",
  (await text(page, "#privacyTitle")).includes("Token serverimizga yuborilmaydi"));
const resp = await page.request.get(SITE);
const csp = resp.headers()["content-security-policy"] || "";
check("CSP: connect-src only api.telegram.org", /connect-src https:\/\/api\.telegram\.org;/.test(csp));
check("CSP: script-src 'self' only, trusted types", csp.includes("script-src 'self';") && csp.includes("require-trusted-types-for 'script'"));
check("no inline <script> or style attributes", !/<script>(?!<\/)|<script(?![^>]*src)[^>]*>|style="/.test(await resp.text()));

console.log("== token field");
await page.fill("#token", "12345:abc");
check("bad token format flagged", (await page.locator("#tokenHint").getAttribute("data-state")) === "bad");
await page.click("#meBtn");
check("action refused with a bad token", await page.locator("#meResult").isHidden());
await page.fill("#token", TOKEN);
check("valid token format accepted", (await page.locator("#tokenHint").getAttribute("data-state")) === "ok");
check("token hidden by default", (await page.locator("#token").getAttribute("type")) === "password");
await page.click("#tokenToggle");
check("show token", (await page.locator("#token").getAttribute("type")) === "text");
await page.click("#tokenToggle");
check("hide token", (await page.locator("#token").getAttribute("type")) === "password");
check("not stored without 'remember'", (await page.evaluate(() => localStorage.getItem("xb.token"))) === null);

console.log("== getMe");
const me = await api("getMe");
await tab(page, "me"); await page.click("#meBtn");
let box = await waitResult(page, "meResult");
check("getMe success banner", await box.locator(".banner.ok").isVisible());
const meText = await box.innerText();
check("username shown", meText.includes("@" + me.result.username));
check("bot id shown", meText.includes(String(me.result.id)));
const rows = await box.locator(".kv-row").count();
check(`every getMe field shown (${rows}/${Object.keys(me.result).length})`, rows === Object.keys(me.result).length);
check("no 'other field' rows (all labelled)", !meText.includes("boshqa maydon"));
await page.screenshot({ path: `${OUT}/desktop-dark-getme.png`, fullPage: true });

console.log("== copy raw JSON");
await box.locator("details.raw summary").click();
await box.locator(".raw-tools button").click();
if (ENGINE === "chromium") {
  const clip = await page.evaluate(() => navigator.clipboard.readText());
  let parsed = null; try { parsed = JSON.parse(clip); } catch {}
  check("raw JSON copied and parses", parsed && parsed.ok === true && parsed.result.id === me.result.id);
} else {
  await page.locator("#toast").waitFor({ state: "visible", timeout: 3000 }).catch(() => {});
  const toastText = await page.locator("#toast").innerText().catch(() => "");
  check("copy reports success", toastText === "Nusxa olindi", toastText);
}

console.log("== setWebhook validation");
await tab(page, "set");
const tryUrl = async (u) => { await page.fill("#whUrl", u); await page.click("#setBtn");
  return (await page.locator("#setErrors").isVisible()) ? page.locator("#setErrors").innerText() : ""; };
check("http:// rejected", (await tryUrl("http://bot.xosting.net/x")).includes("https://"));
check("port 8080 rejected", (await tryUrl("https://bot.xosting.net:8080/x")).includes("8080"));
check("credentials in URL rejected", (await tryUrl("https://a:b@bot.xosting.net/x")).length > 0);
await page.fill("#whUrl", "https://bot.xosting.net/e2e");
await page.fill("#whSecret", "bad secret!"); await page.fill("#whMax", "101"); await page.fill("#whIp", "300.1.1.1");
await page.click("#setBtn");
const ve = await page.locator("#setErrors").innerText();
check("secret, max_connections and IP errors listed", ve.includes("secret_token") && ve.includes("max_connections") && ve.includes("ip_address"));
check("nothing sent to Telegram on validation errors", await page.locator("#setResult").isHidden());
// Validation only: Telegram's answer is mocked so the loop does not hit its rate limit.
const SET_RE = /api\.telegram\.org\/bot.*\/setWebhook$/;
await page.route(SET_RE, (r) => r.fulfill({ status: 200, contentType: "application/json",
  headers: { "access-control-allow-origin": "*" }, body: '{"ok":true,"result":true,"description":"mock"}' }));
for (const p of [80, 88, 443, 8443]) {
  await page.fill("#whSecret", ""); await page.fill("#whMax", ""); await page.fill("#whIp", "");
  await page.fill("#whUrl", `https://bot.xosting.net:${p}/x`);
  await page.click("#setBtn");
  check(`port ${p} accepted by validation`, await page.locator("#setErrors").isHidden());
}
await page.unroute(SET_RE);

console.log("== setWebhook with every option");
await page.fill("#whUrl", "https://bot.xosting.net/e2e-hook");
await page.click("#genSecret");
const secret = await page.inputValue("#whSecret");
check("generated secret is 48 chars of [A-Za-z0-9_-]", /^[A-Za-z0-9_-]{48}$/.test(secret));
await page.fill("#whMax", "7");
await page.fill("#whIp", "82.23.250.213");
await page.check('input[name="upMode"][value="custom"]');
check("29 update type checkboxes", (await page.locator("#upGrid input").count()) === 29);
await page.click("#upNone");
await page.check('#upGrid input[value="message"]');
await page.check('#upGrid input[value="callback_query"]');
await page.check('#upGrid input[value="chat_member"]');
await page.check("#whDrop");
await pause();
await page.click("#setBtn");
box = await waitResult(page, "setResult");
check("setWebhook success", await box.locator(".banner.ok").isVisible(), scrub(await box.innerText()));
let info = (await api("getWebhookInfo")).result;
check("url set", info.url === "https://bot.xosting.net/e2e-hook");
check("max_connections = 7", info.max_connections === 7);
check("ip_address = 82.23.250.213", info.ip_address === "82.23.250.213");
check("allowed_updates = message, callback_query, chat_member",
  JSON.stringify([...(info.allowed_updates || [])].sort()) === JSON.stringify(["callback_query", "chat_member", "message"]));

console.log("== getWebhookInfo in the page");
await tab(page, "info"); await page.click("#infoBtn");
box = await waitResult(page, "infoResult");
const it = await box.innerText();
check("info shows url, max connections, allowed updates", it.includes("e2e-hook") && it.includes("7") && it.includes("callback_query"));

console.log("== allowed_updates 'default' and 'keep'");
await tab(page, "set");
await page.fill("#whSecret", ""); await page.fill("#whMax", ""); await page.fill("#whIp", "");
await page.uncheck("#whDrop");
await page.check('input[name="upMode"][value="keep"]');
await pause(); await page.click("#setBtn"); await waitResult(page, "setResult");
info = (await api("getWebhookInfo")).result;
check("'keep' leaves allowed_updates unchanged", (info.allowed_updates || []).length === 3);
await page.check('input[name="upMode"][value="default"]');
await pause(); await page.click("#setBtn"); await waitResult(page, "setResult");
info = (await api("getWebhookInfo")).result;
check("'default' resets allowed_updates", !info.allowed_updates || !info.allowed_updates.includes("chat_member"));

console.log("== self-signed certificate upload (multipart)");
await page.setInputFiles("#whCert", "/certs/key.pem");
await page.click("#setBtn");
await page.locator("#setErrors").waitFor({ state: "visible", timeout: 5000 }).catch(() => {}); // file is read async
const pk = (await page.locator("#setErrors").isVisible()) ? await page.locator("#setErrors").innerText() : "(no error shown)";
check("private key file refused", pk.includes("PRIVATE KEY"), scrub(pk));
await page.setInputFiles("#whCert", "/certs/cert.pem");
await page.fill("#whUrl", "https://bot.xosting.net:8443/e2e-selfsigned");
await pause(); await page.click("#setBtn");
box = await waitResult(page, "setResult");
check("setWebhook with certificate success", await box.locator(".banner.ok").isVisible(), scrub(await box.innerText()));
info = (await api("getWebhookInfo")).result;
check("has_custom_certificate = true", info.has_custom_certificate === true);
await page.click("#certClear");

console.log("== API error explanation");
await page.fill("#whUrl", "https://nonexistent-e2e.invalid/hook");
await pause(); await page.click("#setBtn");
box = await waitResult(page, "setResult");
const et = await box.innerText();
check("API error shown", await box.locator(".banner.bad").isVisible(), scrub(et));
check("Uzbek explanation shown", await box.locator(".explain").isVisible(), scrub(et));

console.log("== delivery error highlight + Tashkent time (mocked response)");
const errDate = 1764756000; // 2025-12-03 10:00:00 UTC = 15:00:00 Tashkent
const INFO_RE = /api\.telegram\.org\/bot.*\/getWebhookInfo$/;
await page.route(INFO_RE, (r) => r.fulfill({
  status: 200, contentType: "application/json", headers: { "access-control-allow-origin": "*" },
  body: JSON.stringify({ ok: true, result: { url: "https://example.uz/hook", has_custom_certificate: false,
    pending_update_count: 12, last_error_date: errDate, last_error_message: "Wrong response from the webhook: 502 Bad Gateway",
    last_synchronization_error_date: errDate + 60, max_connections: 40, ip_address: "203.0.113.10" } }) }));
await tab(page, "info"); await page.click("#infoBtn");
box = await waitResult(page, "infoResult");
const mt = await box.innerText();
check("last_error_message highlighted", await box.locator(".alert-box:not(.warn) code").first().isVisible() && mt.includes("502 Bad Gateway"));
check("Uzbek explanation for 502", mt.includes("Proksi orqasidagi bot ilovasi ishlamayapti"));
check("sync error highlighted", await box.locator(".alert-box.warn").isVisible());
check("dates in Tashkent time (15:00:00, 15:01:00)", mt.includes("2025-12-03 15:00:00") && mt.includes("2025-12-03 15:01:00"));
check("highlighted rows in table", (await box.locator(".kv-row.hl").count()) === 3);
await page.screenshot({ path: `${OUT}/desktop-dark-webhook-error.png`, fullPage: true });
await page.click('[data-lang="ru"]');
check("RU explanation re-rendered", (await box.innerText()).includes("Приложение бота за прокси не работает"));
await page.click('[data-lang="en"]');
check("EN UI", (await text(page, "#privacyTitle")).includes("never sent to our server"));
await page.click('[data-lang="uz"]');
await page.unroute(INFO_RE);

console.log("== deleteWebhook");
await tab(page, "del"); await page.check("#delDrop"); await pause(); await page.click("#delBtn");
box = await waitResult(page, "delResult");
check("deleteWebhook success", await box.locator(".banner.ok").isVisible());
info = (await api("getWebhookInfo")).result;
check("webhook removed at Telegram", info.url === "");
await tab(page, "info"); await page.click("#infoBtn");
box = await waitResult(page, "infoResult");
const nw = await box.innerText();
check("page reports no webhook", nw.includes("Webhook oʻrnatilmagan"), scrub(nw).slice(0, 300));

console.log("== remember / forget");
await page.check("#remember");
check("stored when 'remember' ticked", (await page.evaluate(() => localStorage.getItem("xb.token"))) === TOKEN);
await page.reload({ waitUntil: "networkidle" });
check("restored after reload", (await page.inputValue("#token")) === TOKEN && await page.isChecked("#remember"));
await page.click("#forget");
check("forget clears storage and field", (await page.evaluate(() => localStorage.getItem("xb.token"))) === null && (await page.inputValue("#token")) === "");

console.log("== theme");
await page.click("#themeBtn");
check("light theme toggled", (await page.locator("html").getAttribute("data-theme")) === "light");
await page.fill("#token", TOKEN); await page.click("#meBtn"); await waitResult(page, "meResult");
await page.screenshot({ path: `${OUT}/desktop-light-getme.png`, fullPage: true });
await page.reload({ waitUntil: "networkidle" });
check("theme remembered", (await page.locator("html").getAttribute("data-theme")) === "light");
check("token gone after reload without 'remember'", (await page.inputValue("#token")) === "");
check(`no console/CSP errors, no leaks (desktop)`, page.problems.length === 0, page.problems.join("; "));
await ctx.close();

console.log("== mobile");
const phone = ENGINE === "firefox"
  ? { viewport: { width: 390, height: 844 }, deviceScaleFactor: 3 }  // Firefox has no mobile emulation
  : ENGINE === "webkit" ? devices["iPhone 13"] : devices["Pixel 7"];
({ ctx, page } = await newPage({ ...phone, colorScheme: "dark" }));
const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
check("no horizontal scroll on mobile", overflow <= 0, String(overflow));
await page.fill("#token", TOKEN); await page.click("#meBtn"); await waitResult(page, "meResult");
await page.screenshot({ path: `${OUT}/mobile-dark-getme.png`, fullPage: true });
await tab(page, "set");
await page.check('input[name="upMode"][value="custom"]');
const overflow2 = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
check("set form fits on mobile", overflow2 <= 0, String(overflow2));
await page.screenshot({ path: `${OUT}/mobile-dark-set.png`, fullPage: true });
check("no console/CSP errors, no leaks (mobile)", page.problems.length === 0, page.problems.join("; "));
await ctx.close();

// leave the bot as found: no webhook
await api("deleteWebhook");
await browser.close();
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
JS

docker run --rm --network host --ipc=host -e SITE="$SITE" -e BROWSER="${BROWSER:-chromium}" \
  -v "$WORK:/w" -v "$WORK/certs:/certs:ro" -v "$OUT:/out" -v "$(readlink -f "$TOKEN_FILE"):/secret/token:ro" -w /w \
  "$PLAYWRIGHT_IMAGE" sh -c 'cd /w && npm init -y >/dev/null 2>&1 && npm i --silent playwright@1.58.0 >/dev/null 2>&1 && node ui.mjs'
rc=$?
echo "screenshots: $OUT"
exit $rc
