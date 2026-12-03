#!/usr/bin/env bash
# Cross-browser smoke test for bot.xosting.net, no real token needed: Chromium, Firefox and
# WebKit (Safari's engine), desktop and phone, with api.telegram.org answered by a mock.
# Also runs once with the Clipboard API removed, like Telegram's in-app browser.
#   deploy/tests/bot-site-smoke.sh [https://bot.xosting.net]
# The full test against the real Bot API is deploy/tests/bot-site-e2e.sh (needs a test token).
set -uo pipefail
SITE="${1:-https://bot.xosting.net}"
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
WORK="$(mktemp -d)"; chmod 755 "$WORK"
trap 'rm -rf "$WORK"' EXIT

cat > "$WORK/smoke.mjs" <<'JS'
import { chromium, firefox, webkit, devices } from "playwright";
const SITE = process.env.SITE;
const TOKEN = "123456789:AAH" + "x".repeat(32);  // token-shaped, never valid
let pass = 0, fail = 0;
const check = (name, cond, extra = "") => {
  if (cond) { pass++; console.log("  \x1b[32mPASS\x1b[0m " + name); }
  else { fail++; console.log("  \x1b[31mFAIL\x1b[0m " + name + (extra ? ": " + extra : "")); }
};
const hook = { url: "", allowed_updates: [] };
function mock(method, body) {
  if (method === "getMe") return { id: 123456789, is_bot: true, first_name: "Smoke", username: "smoke_test_bot",
    can_join_groups: true, can_read_all_group_messages: false, supports_inline_queries: false };
  if (method === "getWebhookInfo") return { url: hook.url, has_custom_certificate: false, pending_update_count: 0,
    ...(hook.url ? { max_connections: 40, ip_address: "82.23.250.213", allowed_updates: hook.allowed_updates } : {}) };
  if (method === "setWebhook") { hook.url = body.url || ""; return true; }
  if (method === "deleteWebhook") { hook.url = ""; return true; }
  return true;
}
async function fieldsOf(req) {
  const ct = req.headers()["content-type"] || "";
  const raw = req.postDataBuffer();
  if (!raw) return {};
  if (ct.includes("json")) return JSON.parse(raw.toString());
  const out = {};
  if (ct.includes("multipart")) {
    for (const m of raw.toString("latin1").matchAll(/name="([^"]+)"\r\n\r\n([\s\S]*?)\r\n--/g)) out[m[1]] = m[2];
  } else for (const [k, v] of new URLSearchParams(raw.toString())) out[k] = v;
  return out;
}

const engines = { chromium, firefox, webkit };
for (const name of Object.keys(engines)) {
  const browser = await engines[name].launch();
  const phone = name === "firefox" ? { viewport: { width: 390, height: 844 } }
    : name === "webkit" ? devices["iPhone 13"] : devices["Pixel 7"];
  const runs = [["desktop", { viewport: { width: 1280, height: 900 } }, false], ["phone", phone, false]];
  if (name === "chromium") runs.push(["no Clipboard API (in-app browser)", phone, true]);
  for (const [label, opts, noClipboard] of runs) {
    console.log(`== ${name}, ${label}`);
    const ctx = await browser.newContext({ ...opts, locale: "uz-UZ",
      ...(name === "chromium" && !noClipboard ? { permissions: ["clipboard-read", "clipboard-write"] } : {}) });
    const page = await ctx.newPage();
    const problems = [];
    page.on("console", (m) => { if (m.type() === "error") problems.push(m.text()); });
    page.on("pageerror", (e) => problems.push(String(e)));
    page.on("dialog", (d) => d.accept());
    if (noClipboard) await page.addInitScript(() => { try { delete Navigator.prototype.clipboard; } catch {} });
    await page.addInitScript(() => { try { localStorage.setItem("xb.lang", "uz"); } catch {} });
    await page.route("https://api.telegram.org/**", async (route) => {
      const req = route.request();
      const headers = { "access-control-allow-origin": "*", "access-control-allow-headers": "*",
        "access-control-allow-methods": "GET, POST, OPTIONS", "content-type": "application/json" };
      if (req.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
      const method = new URL(req.url()).pathname.split("/").pop();
      const result = mock(method, await fieldsOf(req));
      await route.fulfill({ status: 200, headers, body: JSON.stringify({ ok: true, result }) });
    });
    await page.goto(SITE, { waitUntil: "load" });

    const primary = await page.locator("#meBtn").evaluate((b) => {
      const cs = getComputedStyle(b);
      return { img: cs.backgroundImage, color: cs.backgroundColor };
    });
    check("primary button has a visible background", primary.img !== "none" || !/rgba\(0, 0, 0, 0\)|transparent/.test(primary.color),
      JSON.stringify(primary));

    await page.fill("#token", TOKEN);
    await page.click("#tab-me");
    await page.click("#meBtn");
    await page.locator("#meResult").getByText("smoke_test_bot").first().waitFor({ timeout: 8000 }).catch(() => {});
    check("bot info shown", (await page.locator("#meResult").innerText()).includes("smoke_test_bot"));

    const copyBtn = page.locator("#meResult .with-copy button").first();
    if (await copyBtn.count()) {
      await copyBtn.click();
      await page.locator("#toast").waitFor({ state: "visible", timeout: 3000 }).catch(() => {});
      const bad = await page.locator("#toast").evaluate((n) => n.classList.contains("bad"));
      check("copy button works", !bad, await page.locator("#toast").innerText().catch(() => ""));
    } else check("copy button present", false);

    await page.click("#tab-set");
    await page.fill("#whUrl", "https://example.com/hook");
    await page.click("#setBtn");
    await page.waitForFunction(() => document.querySelector("#setResult")?.innerText.trim().length > 0, null,
      { timeout: 8000 }).catch(() => {});
    check("set webhook reaches the API", hook.url === "https://example.com/hook", hook.url);

    await page.click("#tab-info");
    await page.click("#infoBtn");
    await page.locator("#infoResult").getByText("example.com").first().waitFor({ timeout: 8000 }).catch(() => {});
    check("webhook info shows the URL", (await page.locator("#infoResult").innerText()).includes("example.com/hook"));

    await page.click("#tab-del");
    await page.click("#delBtn");
    await page.waitForFunction(() => document.querySelector("#delResult")?.innerText.trim().length > 0, null,
      { timeout: 8000 }).catch(() => {});
    check("delete webhook reaches the API", hook.url === "", hook.url);

    for (const l of ["ru", "en", "uz"]) await page.click(`[data-lang="${l}"]`);
    await page.click("#themeBtn"); await page.click("#themeBtn");
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    check("no horizontal overflow", overflow <= 1, `${overflow}px`);
    check("no console errors or CSP violations", problems.length === 0, problems.join("; ").slice(0, 400));
    await ctx.close();
  }
  await browser.close();
}
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
JS

docker run --rm --network host --ipc=host -e SITE="$SITE" -v "$WORK:/w" -w /w "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm init -y >/dev/null 2>&1 && npm i --silent playwright@1.58.0 >/dev/null 2>&1 && node smoke.mjs'
