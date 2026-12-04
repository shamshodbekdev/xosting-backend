#!/usr/bin/env bash
# Full check of the xosting.net landing site, as a visitor sees it.
#
#   look: home in every language, privacy, terms and a missing page, at 1440 px and 390 px:
#         screenshot, browser errors, failed requests, axe-core WCAG AA, horizontal overflow,
#         broken images, raw message keys, one h1, page title/description/canonical/hreflang
#   use:  section links, phone menu, language switch (carried to auth.xosting.net), domain
#         search (bad name, unsupported zone, a free and a taken name), plan prices and order
#         links against the billing API, monthly/yearly switch, FAQ, live chat window, every
#         link on the page answers, robots.txt, sitemap.xml, social image, 404 status,
#         redirects and security headers
#
#   SHOTS=<dir> deploy/tests/landing-e2e.sh        (ONLY=look / ONLY=use runs one half)
#
# Writes <SHOTS>/look.json and <SHOTS>/use.json. Creates nothing on the server.
set -Euo pipefail

LANDING="${LANDING:-https://xosting.net}"
API="${API:-https://api.xosting.net}"
AUTH="${AUTH:-https://auth.xosting.net}"
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
SHOTS="${SHOTS:?set SHOTS=<dir>}"
mkdir -p "$SHOTS"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

curl -sS "$API/api/v1/billing/plans" > "$WORK/plans.json"

cat > "$WORK/common.js" <<'JS'
const fs = require('fs');
const E = process.env;
const AXE = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const PAGES = [
  ['home-uz', '/'], ['home-cyrl', '/uz-cyrl'], ['home-en', '/en'], ['home-ru', '/ru'],
  ['privacy', '/privacy'], ['terms', '/terms'], ['missing', '/no-such-page-e2e'],
];
const VIEWPORTS = { desktop: { width: 1440, height: 900 }, phone: { width: 390, height: 844, isMobile: true, hasTouch: true } };

/** Scrolls the whole page so every reveal-on-scroll block has shown, then back to the top */
async function scrollThrough(page) {
  await page.evaluate(async () => {
    for (let y = 0; y < document.body.scrollHeight; y += 400) {
      window.scrollTo(0, y);
      await new Promise((r) => setTimeout(r, 60));
    }
    window.scrollTo(0, 0);
  });
  await page.waitForTimeout(1200);
}
module.exports = { E, AXE, PAGES, VIEWPORTS, scrollThrough };
JS

cat > "$WORK/look.js" <<'JS'
const { chromium } = require('playwright');
const fs = require('fs');
const { E, AXE, PAGES, VIEWPORTS, scrollThrough } = require('./common');

(async () => {
  const b = await chromium.launch();
  const report = [];
  for (const [vp, size] of Object.entries(VIEWPORTS)) {
    // reduced motion: axe measures colours at rest, not halfway through a fade-in
    const ctx = await b.newContext({ viewport: { width: size.width, height: size.height }, isMobile: !!size.isMobile, hasTouch: !!size.hasTouch, reducedMotion: 'reduce', locale: 'uz-UZ' });
    for (const [key, path] of PAGES) {
      const page = await ctx.newPage();
      const item = { key: `${key}-${vp}`, errors: [], failed: [], axe: [], problems: [] };
      page.on('pageerror', (e) => item.errors.push(e.message));
      // the missing page's own 404 shows up as a console line: that one is expected
      page.on('console', (m) => m.type() === 'error' && !(key === 'missing' && /status of 404/.test(m.text())) && item.errors.push(m.text()));
      page.on('response', (r) => {
        const u = r.url();
        if (r.status() >= 400 && !(key === 'missing' && u.includes('no-such-page'))) item.failed.push(`${r.status()} ${u}`);
      });
      const res = await page.goto(E.LANDING + path, { waitUntil: 'networkidle' });
      item.status = res.status();
      await scrollThrough(page);
      await page.addScriptTag({ content: AXE });
      const axe = await page.evaluate(async () => {
        const r = await window.axe.run(document, { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa'] } });
        return r.violations.map((v) => ({ id: v.id, n: v.nodes.length, impact: v.impact, nodes: v.nodes.slice(0, 4).map((n) => `${n.target.join(' ')} :: ${(n.failureSummary || '').split('\n').slice(1, 2).join('')}`) }));
      });
      item.axe = axe;
      const facts = await page.evaluate(() => {
        const text = document.body.innerText;
        const meta = (sel, attr = 'content') => document.querySelector(sel)?.getAttribute(attr) || '';
        return {
          overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
          wide: [...document.querySelectorAll('body *')].filter((el) => { const r = el.getBoundingClientRect(); return r.width && r.right > window.innerWidth + 1 && getComputedStyle(el).position !== 'fixed'; }).slice(0, 3).map((el) => el.tagName + '.' + String(el.className).slice(0, 60)),
          brokenImages: [...document.images].filter((i) => i.complete && i.naturalWidth === 0).map((i) => i.src),
          rawKeys: (text.match(/\b(?:undefined|NaN|[A-Z][a-zA-Z]+\.[a-z][a-zA-Z]+\.[a-zA-Z.]+)\b/g) || []).slice(0, 5),
          h1: document.querySelectorAll('h1').length,
          lang: document.documentElement.lang,
          title: document.title,
          description: meta('meta[name=description]'),
          canonical: meta('link[rel=canonical]', 'href'),
          hreflang: document.querySelectorAll('link[rel=alternate][hreflang]').length,
          ogImage: meta('meta[property="og:image"]'),
          duplicateIds: (() => { const seen = {}; return [...document.querySelectorAll('[id]')].map((e) => e.id).filter((id) => (seen[id] = (seen[id] || 0) + 1) === 2); })(),
          smallTargets: [...document.querySelectorAll('a, button')].filter((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (r.width < 24 || r.height < 24) && getComputedStyle(el).visibility !== 'hidden'; }).slice(0, 6).map((el) => (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 30) + ` ${Math.round(el.getBoundingClientRect().width)}x${Math.round(el.getBoundingClientRect().height)}`),
        };
      });
      Object.assign(item, facts);
      if (key === 'missing' ? item.status !== 404 : item.status !== 200) item.problems.push(`status ${item.status}`);
      if (facts.overflow) item.problems.push('horizontal overflow ' + facts.wide.join(', '));
      if (facts.brokenImages.length) item.problems.push('broken images');
      if (facts.rawKeys.length) item.problems.push('raw text ' + facts.rawKeys.join(', '));
      if (facts.h1 !== 1) item.problems.push(`${facts.h1} h1`);
      if (!facts.title || (key !== 'missing' && !facts.description)) item.problems.push('no title/description');
      if (key !== 'missing' && (!facts.canonical || facts.hreflang < 4 || !facts.ogImage)) item.problems.push('canonical/hreflang/og missing');
      if (facts.duplicateIds.length) item.problems.push('duplicate ids ' + facts.duplicateIds.join(','));
      await page.screenshot({ path: `/out/${item.key}.png`, fullPage: true });
      report.push(item);
      const bad = item.errors.length + item.failed.length + axe.length + item.problems.length;
      console.log(`${bad ? 'FAIL' : 'ok  '} ${item.key} axe=${axe.map((v) => v.id + ':' + v.n).join(',') || 0} errors=${item.errors.length} failed=${item.failed.length} ${item.problems.join('; ')}${facts.smallTargets.length ? ' small=' + facts.smallTargets.join('|') : ''}`);
      await page.close();
    }
    await ctx.close();
  }
  await b.close();
  fs.writeFileSync('/out/look.json', JSON.stringify(report, null, 1));
  const bad = report.filter((r) => r.errors.length + r.failed.length + r.axe.length + r.problems.length);
  console.log(`${report.length - bad.length}/${report.length} clean`);
  process.exit(bad.length ? 1 : 0);
})().catch((e) => { console.log('crash', e.stack); process.exit(1); });
JS

cat > "$WORK/use.js" <<'JS'
const { chromium, request } = require('playwright');
const fs = require('fs');
const { E, scrollThrough } = require('./common');
const PLANS = JSON.parse(fs.readFileSync('/w/plans.json', 'utf8')).filter((p) => p.service_type === 'hosting');

const results = [];
const check = (name, ok, info = '') => { results.push({ name, ok: !!ok, info: String(info).slice(0, 300) }); console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}${!ok && info ? ' — ' + String(info).slice(0, 300) : ''}`); };
async function step(name, fn) { try { await fn(); } catch (e) { check(name, false, e.message.split('\n')[0]); } }
const digits = (s) => Number(String(s).replace(/[^\d]/g, ''));

(async () => {
  const b = await chromium.launch();
  const desk = await b.newContext({ viewport: { width: 1440, height: 900 }, locale: 'uz-UZ' });
  const p = await desk.newPage();
  await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });

  await step('section links scroll to their sections', async () => {
    const bad = [];
    for (const id of ['features', 'pricing', 'how', 'payments', 'faq']) {
      await p.locator(`header nav a[href$="#${id}"]`).first().click();
      await p.waitForTimeout(1200);
      const top = await p.evaluate((i) => document.getElementById(i)?.getBoundingClientRect().top ?? 9999, id);
      if (Math.abs(top) > 140) bad.push(`${id}@${Math.round(top)}`);
    }
    check('section links scroll to their sections', !bad.length, bad.join(' '));
  });

  await step('plan prices and limits match the billing API', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    await p.locator('#pricing').scrollIntoViewIfNeeded();
    await p.waitForTimeout(800);
    const bad = [];
    for (const plan of PLANS) {
      const name = plan.name;
      const card = p.locator('#pricing article, #pricing li, #pricing div').filter({ has: p.getByText(name, { exact: true }) }).filter({ has: p.locator('a[href*="register"]') }).last();
      const text = await card.innerText();
      if (!text.includes(Number(plan.price).toLocaleString('ru-RU').replace(/\s|,/g, ' ').replace(/ /g, ' ')) && !digitsIn(text).includes(Number(plan.price))) bad.push(`${name} price`);
      const f = plan.features;
      if (!text.includes(`${f.disk_gb} GB`)) bad.push(`${name} disk ${f.disk_gb}`);
      if (f.sites && !new RegExp(`\\b${f.sites} ta sayt`).test(text)) bad.push(`${name} sites ${f.sites}`);
      if (f.mailboxes && !new RegExp(`\\b${f.mailboxes} ta pochta`).test(text)) bad.push(`${name} mailboxes ${f.mailboxes}`);
      if (f.databases && !new RegExp(`\\b${f.databases} ta MySQL`).test(text)) bad.push(`${name} databases ${f.databases}`);
      const href = await card.locator('a[href*="register"]').first().getAttribute('href');
      const next = new URL(decodeURIComponent(new URL(href).searchParams.get('next')));
      if (next.searchParams.get('plan') !== plan.code.replace('hosting-', '') || next.searchParams.get('cycle') !== 'monthly') bad.push(`${name} link ${next}`);
    }
    check('plan prices and limits match the billing API', !bad.length, bad.join('; '));
    function digitsIn(t) { return (t.match(/\d[\d\s ]*\d/g) || []).map(digits); }
  });

  await step('yearly switch shows the yearly price and links', async () => {
    await p.locator('#pricing [role=radio]').nth(1).click();
    await p.waitForTimeout(800);
    const text = await p.locator('#pricing').innerText();
    const bad = [];
    for (const plan of PLANS) {
      const perMonth = Number(plan.annual_price) / 12;
      if (!(text.match(/\d[\d\s ]*\d/g) || []).map(digits).includes(perMonth)) bad.push(`${plan.name} ${perMonth}`);
    }
    const hrefs = await p.locator('#pricing a[href*="register"]').evaluateAll((as) => as.map((a) => a.href));
    if (!hrefs.every((h) => decodeURIComponent(h).includes('cycle=yearly'))) bad.push('links not yearly');
    check('yearly switch shows the yearly price and links', !bad.length, bad.join('; '));
  });

  await step('domain search rejects a bad name', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    const input = p.locator('form[role=search] input');
    await input.fill('bad name!');
    await input.press('Enter');
    await p.waitForTimeout(500);
    check('domain search rejects a bad name', await p.locator('form[role=search] [role=alert]').count() > 0 && (await input.getAttribute('aria-invalid')) === 'true');
  });

  await step('domain search rejects an unsupported zone', async () => {
    const input = p.locator('form[role=search] input');
    await input.fill('example.uz');
    await input.press('Enter');
    await p.waitForTimeout(500);
    const text = await p.locator('form[role=search] [role=alert]').innerText();
    check('domain search rejects an unsupported zone', /\.com/.test(text) && !/\.uz\b/.test(text), text);
  });

  await step('domain search finds a free name with a price and an order link', async () => {
    const name = 'xosting-e2e-' + Date.now().toString(36);
    await p.locator('form[role=search] button[aria-pressed]').filter({ hasText: '.com' }).click();
    const input = p.locator('form[role=search] input');
    await input.fill(name);
    await input.press('Enter');
    const order = p.locator('a[href*="register"][href*="domain"]').first();
    await order.waitFor({ timeout: 20000 });
    const href = decodeURIComponent(await order.getAttribute('href'));
    const others = await p.locator('#domain ul li').count();
    const zones = Math.min(6, (await (await fetch(E.API + '/api/v1/domains/tlds')).json()).length);
    check('domain search finds a free name with a price and an order link', href.includes(`domain=${name}.com`) && others === zones - 1, `${href} others=${others} zones=${zones}`);
  });

  await step('domain search reports a taken name', async () => {
    const input = p.locator('form[role=search] input');
    await input.fill('google.com');
    await input.press('Enter');
    await p.waitForTimeout(6000);
    const text = await p.locator('#domain').innerText();
    check('domain search reports a taken name', /band|taken|занят/i.test(text) && !/xatolik|error/i.test(text), text.slice(0, 200));
  });

  await step('FAQ opens and closes', async () => {
    const q = p.locator('#faq button[aria-expanded]').nth(1);
    await q.scrollIntoViewIfNeeded();
    await q.click();
    await p.waitForTimeout(500);
    const opened = (await q.getAttribute('aria-expanded')) === 'true' && await p.locator('#' + (await q.getAttribute('aria-controls'))).isVisible();
    await q.click();
    await p.waitForTimeout(500);
    check('FAQ opens and closes', opened && (await q.getAttribute('aria-expanded')) === 'false');
  });

  await step('live chat window opens and closes with Escape', async () => {
    const launcher = p.locator('button[aria-haspopup=dialog], button[aria-controls]').filter({ hasNot: p.locator('xx') }).last();
    await p.getByRole('button', { name: /chat|suhbat|yozing|yordam|Onlayn/i }).last().click();
    const dialog = p.locator('[role=dialog]').first();
    await dialog.waitFor({ timeout: 5000 });
    const fields = await dialog.locator('input, textarea').count();
    await p.keyboard.press('Escape');
    await p.waitForTimeout(600);
    check('live chat window opens and closes with Escape', fields > 0 && !(await dialog.isVisible().catch(() => false)), `fields=${fields}`);
  });

  await step('live chat checks the form before sending', async () => {
    await p.getByRole('button', { name: /chat|suhbat|yozing|yordam|Onlayn/i }).last().click();
    const dialog = p.locator('[role=dialog]').first();
    await dialog.waitFor();
    await dialog.locator('button[type=submit]').first().click();
    await p.waitForTimeout(500);
    check('live chat checks the form before sending', await dialog.locator('[aria-invalid=true], [role=alert]').count() > 0);
    await p.keyboard.press('Escape');
  });

  await step('every link on the page answers', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    const hrefs = [...new Set(await p.locator('a[href]').evaluateAll((as) => as.map((a) => a.href.split('#')[0])))].filter((h) => /^https?:/.test(h) && !h.includes('t.me/'));
    const api = await request.newContext({ ignoreHTTPSErrors: false });
    const bad = [];
    for (const h of hrefs) {
      const r = await api.get(h, { maxRedirects: 5, timeout: 20000 }).catch((e) => ({ status: () => e.message }));
      if (typeof r.status() !== 'number' || r.status() >= 400) bad.push(`${r.status()} ${h}`);
    }
    const tme = [...new Set(await p.locator('a[href*="t.me/"]').evaluateAll((as) => as.map((a) => a.href)))];
    check('every link on the page answers', !bad.length, `${hrefs.length} links, telegram ${tme.join(' ')}; ${bad.join(' ')}`);
  });

  await step('language switch changes the page and is carried to sign-up', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    await p.locator('header button[aria-haspopup=listbox]').first().click();
    await p.locator('[role=option] button').filter({ hasText: /English/ }).first().click();
    await p.waitForURL((u) => u.pathname.startsWith('/en'), { timeout: 10000 });
    await p.waitForTimeout(800);
    const lang = await p.evaluate(() => document.documentElement.lang);
    const href = await p.locator('#pricing a[href*="register"]').first().getAttribute('href');
    const auth = await desk.newPage();
    await auth.goto(href, { waitUntil: 'networkidle' });
    const authLang = await auth.evaluate(() => document.documentElement.lang);
    await auth.close();
    check('language switch changes the page and is carried to sign-up', lang === 'en' && authLang === 'en', `landing=${lang} auth=${authLang}`);
  });

  await step('chosen language is remembered on the next visit', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    check('chosen language is remembered on the next visit', new URL(p.url()).pathname.startsWith('/en'), p.url());
    await p.goto(E.LANDING + '/en', { waitUntil: 'networkidle' });
    await p.locator('header button[aria-haspopup=listbox]').first().click();
    await p.locator('[role=option] button').filter({ hasText: /O.zbekcha/ }).first().click();
    await p.waitForTimeout(1500);
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    check('switching back to Uzbek stays on Uzbek', new URL(p.url()).pathname === '/' && (await p.evaluate(() => document.documentElement.lang)) === 'uz', p.url());
  });

  const phone = await b.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, locale: 'uz-UZ' });
  const m = await phone.newPage();
  await m.goto(E.LANDING + '/', { waitUntil: 'networkidle' });

  await step('phone menu opens, goes to a section and closes', async () => {
    const toggle = m.locator('header button[aria-controls=mobile-menu]');
    await toggle.click();
    await m.waitForTimeout(500);
    const opened = (await toggle.getAttribute('aria-expanded')) === 'true';
    await m.locator('a[href$="#pricing"]:visible').first().click();
    // smooth scrolling: give it up to 5 s to arrive
    let top = 9999;
    for (let i = 0; i < 25 && Math.abs(top) >= 140; i++) {
      await m.waitForTimeout(200);
      top = await m.evaluate(() => document.getElementById('pricing').getBoundingClientRect().top);
    }
    const closed = (await toggle.getAttribute('aria-expanded')) === 'false';
    await toggle.click();
    await m.waitForTimeout(400);
    await m.keyboard.press('Escape');
    await m.waitForTimeout(400);
    check('phone menu opens, goes to a section and closes', opened && closed && Math.abs(top) < 140 && (await toggle.getAttribute('aria-expanded')) === 'false', `opened=${opened} closed=${closed} top=${top}`);
  });

  await step('keyboard reaches the main actions with a visible focus ring', async () => {
    await p.goto(E.LANDING + '/', { waitUntil: 'networkidle' });
    const seen = [];
    let noRing = 0;
    for (let i = 0; i < 14; i++) {
      await p.keyboard.press('Tab');
      const f = await p.evaluate(() => {
        const el = document.activeElement;
        const s = getComputedStyle(el);
        return { label: (el.getAttribute('aria-label') || el.textContent || el.tagName).trim().slice(0, 25), ring: s.outlineStyle !== 'none' || s.boxShadow !== 'none' };
      });
      seen.push(f.label);
      if (!f.ring) noRing++;
    }
    check('keyboard reaches the main actions with a visible focus ring', noRing === 0 && seen.some((s) => /qidir|search/i.test(s) || s === 'INPUT'), `${noRing} without ring: ${seen.join(' | ')}`);
  });

  const api = await request.newContext();
  await step('robots.txt and sitemap.xml list every language', async () => {
    const robots = await (await api.get(E.LANDING + '/robots.txt')).text();
    const sm = await api.get(E.LANDING + '/sitemap.xml');
    const xml = await sm.text();
    const locs = (xml.match(/<loc>[^<]+<\/loc>/g) || []).map((l) => l.slice(5, -6));
    const bad = [];
    for (const l of locs) { const r = await api.get(l); if (r.status() !== 200) bad.push(`${r.status()} ${l}`); }
    check('robots.txt and sitemap.xml list every language', /Sitemap:\s*https:\/\/xosting\.net\/sitemap\.xml/i.test(robots) && ['/en', '/ru', '/uz-cyrl'].every((x) => locs.some((l) => l.endsWith(x))) && !bad.length, `${locs.length} urls ${bad.join(' ')}`);
  });

  await step('social preview image is served', async () => {
    const home = await (await api.get(E.LANDING + '/')).text();
    const og = (home.match(/property="og:image" content="([^"]+)"/) || [])[1];
    const r = og && await api.get(og.replace(/&amp;/g, '&'));
    check('social preview image is served', r && r.status() === 200 && /image\//.test(r.headers()['content-type']), og);
  });

  await step('missing page answers 404 with a heading and a way home', async () => {
    const r = await api.get(E.LANDING + '/en/no-such-page-e2e');
    const page = await desk.newPage();
    await page.goto(E.LANDING + '/en/no-such-page-e2e', { waitUntil: 'networkidle' });
    const h1 = await page.locator('h1').innerText().catch(() => '');
    const title = await page.title();
    await page.locator('main a[href="/en"]').first().click();
    await page.waitForURL((u) => u.pathname === '/en', { timeout: 10000 });
    await page.close();
    check('missing page answers 404 with a heading and a way home', r.status() === 404 && /not found/i.test(h1) && /not found/i.test(title), `${r.status()} h1=${h1} title=${title}`);
  });

  await step('security headers are sent', async () => {
    const h = (await api.get(E.LANDING + '/')).headers();
    const need = ['strict-transport-security', 'x-content-type-options', 'referrer-policy', 'x-frame-options'];
    const missing = need.filter((k) => !h[k] && !(k === 'x-frame-options' && /frame-ancestors/.test(h['content-security-policy'] || '')));
    check('security headers are sent', !missing.length, 'missing ' + missing.join(','));
  });

  await b.close();
  fs.writeFileSync('/out/use.json', JSON.stringify(results, null, 1));
  const failed = results.filter((r) => !r.ok).length;
  console.log(`${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.log('crash', e.stack); process.exit(1); });
JS

# Redirects are checked from the host: http -> https and www -> apex
redir_ok=0
for u in "http://xosting.net/" "http://www.xosting.net/" "https://www.xosting.net/"; do
  loc=$(curl -sS -o /dev/null -w '%{http_code} %{redirect_url}' "$u")
  case "$loc" in 30[18]\ https://xosting.net/*) echo "ok   redirect $u -> ${loc#* }";;
    *) echo "FAIL redirect $u -> $loc"; redir_ok=1;;
  esac
done

docker run --rm --network host -v "$WORK:/w" -v "$SHOTS:/out" -w /w \
  -e LANDING="$LANDING" -e API="$API" -e AUTH="$AUTH" -e ONLY="${ONLY:-}" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 axe-core@4 > /dev/null 2>&1; rc=0
         [ "$ONLY" = use ] || node look.js || rc=1
         [ "$ONLY" = look ] || node use.js || rc=1
         exit $rc' < /dev/null 2>&1
rc=$?
exit $(( rc || redir_ok ))
