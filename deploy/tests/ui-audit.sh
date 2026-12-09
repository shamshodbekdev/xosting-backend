#!/usr/bin/env bash
# Visual and accessibility audit of my.xosting.net (both themes, desktop and phone) and of
# auth.xosting.net / xosting.net, as a signed-in customer with real data: an active hosting,
# an unpaid invoice, a pending top-up and a support ticket.
#
#   every page x {dark, light} x {1440 px, 390 px}: screenshot, browser errors, failed API
#   calls, axe-core WCAG AA checks (colour contrast included), horizontal overflow
#   the main windows (change plan, pay invoice, new ticket) in both themes
#   then uses it: every language, theme switch, profile, password, ticket, PDF and CSV,
#   pay and top-up windows, domain form, sign out (ONLY=look / ONLY=use runs one half)
#
#   SHOTS=<dir> deploy/tests/ui-audit.sh     (root on the ISPmanager host)
#
# Writes <SHOTS>/report.json. Creates one customer (e2e-ui-*@example.com) and deletes it and
# everything it made at the end (KEEP=1 keeps it).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
LANDING="${LANDING:-https://xosting.net}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
SHOTS="${SHOTS:?set SHOTS=<dir>}"
mkdir -p "$SHOTS"

WORK="$(mktemp -d)"
req() {
  local method="$1" path="$2"; shift 2
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$API$path" -H "Origin: $MY_ORIGIN" "$@"
}
json() { jq -r "$1" "$WORK/body"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }

TS=$(date +%s)
EMAIL="e2e-ui-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"; USER_ID=""

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" != 1 ] && [ -n "$USER_ID" ]; then
    for u in $(sql hosting_db "select panel_username from hosting_accounts where user_id='$USER_ID'"); do
      id "$u" > /dev/null 2>&1 && timeout 300 $MGR -m ispmgr user.delete elid="$u" > /dev/null
    done
    sql hosting_db "delete from hosting_accounts where user_id='$USER_ID'" > /dev/null
    sql domain_db "delete from domains where user_id='$USER_ID'" > /dev/null
    sql billing_db "begin;
      delete from billing_wallettransaction where user_id='$USER_ID';
      delete from billing_payment where user_id='$USER_ID';
      delete from billing_deposit where user_id='$USER_ID';
      delete from billing_invoiceline where invoice_id in (select id from billing_invoice where user_id='$USER_ID');
      delete from billing_invoice where user_id='$USER_ID';
      delete from billing_subscription where user_id='$USER_ID';
      delete from billing_wallet where user_id='$USER_ID';
      commit;" > /dev/null
    sql support_db "begin;
      delete from ticket_messages where ticket_id in (select id from tickets where user_id='$USER_ID');
      delete from tickets where user_id='$USER_ID';
      commit;" > /dev/null
    sql auth_db "begin;
      delete from token_blacklist_blacklistedtoken where token_id in
        (select id from token_blacklist_outstandingtoken where user_id='$USER_ID');
      delete from token_blacklist_outstandingtoken where user_id='$USER_ID';
      delete from accounts_user where id='$USER_ID';
      commit;" > /dev/null
    echo "test customer and its records deleted"
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

curl -sS -o "$WORK/body" -X POST "$API/api/v1/auth/register" -H "Origin: $AUTH_ORIGIN" \
  -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"Aziz\",\"last_name\":\"Karimov\",\"client\":\"customer\"}"
USER_ID=$(json '.user.id // .id // empty')
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null  # my.xosting.net needs a confirmed e-mail
req POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}" > /dev/null
CH=(-H "Authorization: Bearer $(json .access)")
"${DC[@]}" exec -T -e "U=$USER_ID" billing-service python manage.py shell -c '
import os
from decimal import Decimal
from django.db import transaction
from apps.billing import wallet
from apps.billing.models import WalletTransaction
with transaction.atomic():
    w = wallet._locked_wallet(os.environ["U"])
    wallet._post(w, kind=WalletTransaction.Kind.ADJUSTMENT, amount=Decimal("100000"), description="ui-audit")
' < /dev/null > /dev/null 2>&1
req POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-business","billing_cycle":"monthly","resource_ref":"xs.xosting.net"}' > /dev/null
SUB=$(json .subscription.id)
req POST "/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${CH[@]}" > /dev/null
req POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-start","billing_cycle":"yearly","resource_ref":"xs.xosting.net"}' > /dev/null
printf '\x89PNG\r\n\x1a\n' > "$WORK/receipt.png"
req POST /api/v1/billing/deposits "${CH[@]}" -F amount=50000 -F method=humo \
  -F "receipt=@$WORK/receipt.png;type=image/png" > /dev/null
req POST /api/v1/support/tickets "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"subject":"Saytim ochilmayapti","body":"Assalomu alaykum, saytim ochilmayapti."}' > /dev/null
for _ in $(seq 90); do
  req GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  [ "$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .status' "$WORK/body")" = active ] && break
  sleep 2
done
echo "customer ready: hosting $(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | "\(.domain) \(.status)"' "$WORK/body")"

cat > "$WORK/audit.js" <<'JS'
const { chromium } = require('playwright');
const fs = require('fs');
const AXE = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const E = process.env;
const report = [];

const MY_PAGES = [
  ['overview', '/dashboard'], ['services', '/dashboard/services'], ['domains', '/dashboard/domains'],
  ['plans', '/dashboard/plans'], ['checkout', '/dashboard/plans/checkout?plan=business&cycle=yearly'],
  ['billing', '/dashboard/billing'], ['payments', '/dashboard/payments'], ['deposit', '/dashboard/deposit'],
  ['support', '/dashboard/support'], ['settings', '/dashboard/settings'],
];
const VIEWPORTS = { desktop: { width: 1440, height: 900 }, phone: { width: 390, height: 844 } };

async function audit(page, key, { axe = true } = {}) {
  const item = { key, errors: [], api: [], axe: [], overflow: false };
  await page.waitForTimeout(1200);
  await page.screenshot({ path: `/out/${key}.png`, fullPage: true });
  item.overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  if (axe) {
    await page.addScriptTag({ content: AXE });
    const res = await page.evaluate(async () => {
      const r = await window.axe.run(document, { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa'] } });
      return r.violations.map((v) => ({
        id: v.id, impact: v.impact,
        nodes: v.nodes.slice(0, 6).map((n) => ({ target: n.target.join(' '), summary: (n.failureSummary || '').split('\n').slice(1, 2).join(' ').slice(0, 160), html: n.html.slice(0, 140) })),
        count: v.nodes.length,
      }));
    });
    item.axe = res;
  }
  return item;
}

(async () => {
  const b = await chromium.launch();
  for (const [vp, size] of Object.entries(VIEWPORTS)) {
    const ctx = await b.newContext({ viewport: size, deviceScaleFactor: 1 });
    const p = await ctx.newPage();
    let errors = [], api = [];
    p.on('console', (m) => m.type() === 'error' && errors.push(m.text().slice(0, 200)));
    p.on('pageerror', (e) => errors.push(e.message.slice(0, 200)));
    p.on('response', (r) => { if (r.url().startsWith(E.API) && r.status() >= 400) api.push(`${r.status()} ${r.request().method()} ${r.url().replace(E.API, '')}`); });
    const take = async (key, opts) => { const it = await audit(p, key, opts); it.errors = errors; it.api = api; report.push(it); errors = []; api = []; };

    // public sites (dark only) before signing in
    for (const [name, url] of [['landing', E.LANDING + '/'], ['auth-login', E.AUTH + '/'], ['auth-register', E.AUTH + '/register'], ['auth-forgot', E.AUTH + '/forgot-password']]) {
      errors = []; api = [];
      await p.goto(url, { waitUntil: 'networkidle' }).catch(() => {});
      await take(`${vp}-${name}`);
    }
    // sign in
    await p.goto(E.AUTH + '/?next=' + encodeURIComponent(E.MY + '/dashboard'), { waitUntil: 'networkidle' });
    await p.fill('input[type=email]', E.EMAIL);
    await p.fill('input[type=password]', E.PASSWORD);
    await p.click('button[type=submit]');
    await p.waitForURL((u) => new URL(u).hostname === new URL(E.MY).hostname, { timeout: 30000 });

    for (const theme of ['dark', 'light']) {
      await p.evaluate((t) => localStorage.setItem('xosting-theme', t), theme);
      for (const [name, path] of MY_PAGES) {
        errors = []; api = [];
        await p.goto(E.MY + path, { waitUntil: 'networkidle' }).catch(() => {});
        await take(`${vp}-${theme}-${name}`);
      }
      // windows
      const windows = [
        ['change-plan', '/dashboard/services', async () => { await p.getByRole('button', { name: "Tarifni o'zgartirish" }).first().click(); await p.getByRole('radio', { name: /Premium/ }).click(); await p.getByText("Hozir to'lanadi").waitFor({ timeout: 15000 }); }],
        ['pay-invoice', '/dashboard/billing', async () => { await p.getByRole('button', { name: /To'lash/ }).first().click(); await p.locator('dialog[open], [role=dialog]').first().waitFor({ timeout: 15000 }); }],
        ['new-ticket', '/dashboard/support', async () => { await p.getByRole('button', { name: /Yangi murojaat|Murojaat yuborish|Yangi/ }).first().click(); await p.locator('dialog[open], [role=dialog], form textarea').first().waitFor({ timeout: 15000 }); }],
      ];
      for (const [name, path, open] of windows) {
        errors = []; api = [];
        await p.goto(E.MY + path, { waitUntil: 'networkidle' }).catch(() => {});
        try { await open(); await take(`${vp}-${theme}-window-${name}`); }
        catch (e) { report.push({ key: `${vp}-${theme}-window-${name}`, openFailed: e.message.split('\n')[0] }); await p.screenshot({ path: `/out/${vp}-${theme}-window-${name}-FAILED.png` }); }
        await p.keyboard.press('Escape').catch(() => {});
      }
    }
    await ctx.close();
  }
  await b.close();
  fs.writeFileSync('/out/report.json', JSON.stringify(report, null, 1));
  console.log('done', report.length);
})().catch((e) => { fs.writeFileSync('/out/report.json', JSON.stringify(report, null, 1)); console.log('crash', e.message); process.exit(1); });
JS
cat > "$WORK/use.js" <<'JS'
// What a customer does: every action is checked against what the server then holds.
const { chromium } = require('playwright');
const fs = require('fs');
const E = process.env;
const results = [];
const check = (name, ok, detail = '') => { results.push({ name, ok: !!ok, detail }); console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ' — ' + detail : ''}`); };
const MY_PAGES = ['/dashboard', '/dashboard/services', '/dashboard/domains', '/dashboard/plans', '/dashboard/plans/checkout?plan=business',
  '/dashboard/billing', '/dashboard/payments', '/dashboard/deposit', '/dashboard/support', '/dashboard/settings'];

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
  const p = await ctx.newPage();
  const errors = [];
  p.on('pageerror', (e) => errors.push(e.message.slice(0, 160)));
  const step = async (name, fn) => { try { await fn(); } catch (e) { check(name, false, e.message.split('\n')[0].slice(0, 200)); } };

  await p.goto(E.AUTH + '/?next=' + encodeURIComponent(E.MY + '/dashboard'), { waitUntil: 'networkidle' });
  await p.fill('input[type=email]', E.EMAIL);
  await p.fill('input[type=password]', E.PASSWORD);
  await p.click('button[type=submit]');
  await p.waitForURL((u) => new URL(u).hostname === new URL(E.MY).hostname, { timeout: 30000 });
  check('sign in through auth.xosting.net', true);

  // every page in every language: no raw message keys, no "undefined"/"NaN", no crash
  for (const loc of ['', '/uz-cyrl', '/en', '/ru']) {
    const bad = [];
    for (const path of MY_PAGES) {
      errors.length = 0;
      await p.goto(E.MY + loc + path, { waitUntil: 'networkidle' });
      await p.waitForTimeout(500);
      const text = await p.evaluate(() => document.body.innerText);
      const raw = text.match(/\b(Dashboard|Common|Metadata|Nav)\.[A-Za-z]+[\w.]*/g) || [];
      const junk = text.match(/\b(undefined|NaN|null)\b|\[object Object\]|\{[a-z]+\}/g) || [];
      if (raw.length || junk.length || errors.length) bad.push(`${path}: ${[...raw, ...junk, ...errors].slice(0, 3).join(', ')}`);
    }
    check(`all pages read correctly in ${loc || '/uz'}`, bad.length === 0, bad.join(' | '));
  }

  await step('theme button switches the theme and remembers it', async () => {
    await p.goto(E.MY + '/dashboard', { waitUntil: 'networkidle' });
    const before = await p.evaluate(() => document.documentElement.getAttribute('data-theme') || 'dark');
    await p.getByRole('button', { name: /mavzu|Yorug'|Qorong'i/i }).first().click();
    const after = await p.evaluate(() => document.documentElement.getAttribute('data-theme'));
    await p.reload({ waitUntil: 'networkidle' });
    const kept = await p.evaluate(() => document.documentElement.getAttribute('data-theme'));
    check('theme button switches the theme and remembers it', after !== before && kept === after, `${before} -> ${after}, after reload ${kept}`);
  });

  await step('profile name and phone are saved', async () => {
    await p.goto(E.MY + '/dashboard/settings', { waitUntil: 'networkidle' });
    await p.fill('#profile-name', 'Aziz Karimovich');
    await p.fill('#profile-phone', '+998 90 123 45 67');
    await p.locator('form:has(#profile-name) button[type=submit]').click();
    await p.waitForTimeout(1500);
    await p.reload({ waitUntil: 'networkidle' });
    const name = await p.inputValue('#profile-name'), phone = await p.inputValue('#profile-phone');
    check('profile name and phone are saved', name === 'Aziz Karimovich' && phone.replace(/\D/g, '') === '998901234567', `${name} / ${phone}`);
  });

  await step('password change works with the new password only', async () => {
    const next = E.PASSWORD + 'X9';
    await p.fill('#password-current', E.PASSWORD);
    await p.fill('#password-new', next);
    await p.fill('#password-confirm', next);
    await p.locator('form:has(#password-current) button[type=submit]').click();
    await p.waitForTimeout(2000);
    const login = async (pw) => (await p.request.post(E.API + '/api/v1/auth/token', { headers: { Origin: E.AUTH }, data: { email: E.EMAIL, password: pw, client: 'customer' } })).status();
    const [n, o] = [await login(next), await login(E.PASSWORD)];
    check('password change works with the new password only', n === 200 && o !== 200, `new ${n}, old ${o}`);
  });

  await step('support ticket is sent and listed', async () => {
    await p.goto(E.MY + '/dashboard/support', { waitUntil: 'networkidle' });
    await p.getByRole('button', { name: /Yangi murojaat/ }).first().click();
    await p.fill('#ticket-subject', 'Pochta sozlamalari');
    await p.fill('#ticket-message', 'Pochta qutisini qanday yarataman? Iltimos yordam bering.');
    await p.locator('form button[type=submit]').last().click();
    await p.getByText('Pochta sozlamalari').first().waitFor({ timeout: 15000 });
    check('support ticket is sent and listed', true);
  });

  await step('invoice PDF downloads', async () => {
    await p.goto(E.MY + '/dashboard/billing', { waitUntil: 'networkidle' });
    const [dl] = await Promise.all([p.waitForEvent('download', { timeout: 45000 }), p.getByRole('button', { name: /PDF/ }).first().click()]);
    const size = fs.statSync(await dl.path()).size;
    check('invoice PDF downloads', dl.suggestedFilename().endsWith('.pdf') && size > 1000, `${dl.suggestedFilename()} ${size} bytes`);
  });

  await step('payments CSV downloads', async () => {
    await p.goto(E.MY + '/dashboard/payments', { waitUntil: 'networkidle' });
    const [dl] = await Promise.all([p.waitForEvent('download', { timeout: 20000 }), p.getByRole('button', { name: /CSV/ }).first().click()]);
    const text = fs.readFileSync(await dl.path(), 'utf8');
    check('payments CSV downloads', text.includes('ui-audit') && text.split('\n').length >= 3, `${text.split('\n').length} lines`);
  });

  await step('pay an invoice from the balance', async () => {
    await p.goto(E.MY + '/dashboard/billing', { waitUntil: 'networkidle' });
    await p.getByRole('button', { name: /To'lash/ }).first().click();
    const dialog = p.locator('[role=dialog]').first();
    await dialog.waitFor();
    check('pay window explains a short balance', await dialog.getByText(/yetishmaydi|yetarli emas/i).count() > 0);
    await p.keyboard.press('Escape');
  });

  await step('top-up rejects an amount below the minimum', async () => {
    await p.goto(E.MY + '/dashboard/deposit', { waitUntil: 'networkidle' });
    await p.locator('input[inputmode=numeric], input[name=amount]').first().fill('500');
    await p.locator('form button[type=submit]').filter({ hasText: "To'lash" }).first().click();
    await p.waitForTimeout(800);
    check('top-up rejects an amount below the minimum', new URL(p.url()).hostname === new URL(E.MY).hostname && (await p.getByText(/Minimal|kamida/i).count()) > 0);
  });

  await step('domain search shows free names with prices', async () => {
    await p.goto(E.MY + '/dashboard/domains', { waitUntil: 'networkidle' });
    await p.getByRole('button', { name: 'Yangi domen' }).click();
    await p.fill('#domain-search', 'yaroqsiz nom!');
    await p.getByRole('button', { name: 'Tekshirish' }).click();
    await p.waitForTimeout(1500);
    const invalid = (await p.getByText(/Nom noto'g'ri/).count()) > 0;
    await p.fill('#domain-search', E.DOMAIN_LABEL);
    await p.getByRole('button', { name: 'Tekshirish' }).click();
    await p.getByText(/natijalar/).first().waitFor({ timeout: 20000 });
    const free = await p.getByText("Bo'sh", { exact: true }).count();
    const priced = await p.getByText(/so.m/).count();
    check('domain search shows free names with prices', invalid && free > 0 && priced > 0, `invalid=${invalid} free=${free} priced=${priced}`);
  });

  await step('buying a domain opens the pay window and the card explains it', async () => {
    const row = p.locator('li').filter({ hasText: E.DOMAIN_LABEL + '.com' });
    await row.getByRole('button', { name: /Sotib olish/ }).click();
    const order = p.locator('[role=dialog]').first();
    await order.getByText('Keyin nima bo\'ladi?').waitFor();
    await order.getByRole('button', { name: 'Buyurtma berish' }).click();
    await p.getByRole('dialog').getByText(/To.lash|to.lov/i).first().waitFor({ timeout: 20000 });
    await p.keyboard.press('Escape');
    await p.waitForTimeout(500);
    const card = p.locator('li').filter({ hasText: E.DOMAIN_LABEL + '.com' });
    const waiting = (await card.getByText("To'lov kutilmoqda").count()) > 0;
    const payButton = (await card.getByRole('button', { name: /To.lash/ }).count()) > 0;
    check('buying a domain opens the pay window and the card explains it', waiting && payButton, `waiting=${waiting} pay=${payButton}`);
  });

  await step('price list and transfer form are clear', async () => {
    await p.goto(E.MY + '/dashboard/domains', { waitUntil: 'networkidle' });
    await p.screenshot({ path: '/out/domains-mine.png' });
    await p.getByRole('button', { name: 'Narxlar', exact: true }).click({ timeout: 10000 });
    const zones = await p.locator('table tbody tr').count();
    await p.screenshot({ path: '/out/domains-prices.png' });
    await p.getByRole('button', { name: "Ko'chirib kelish", exact: true }).click({ timeout: 10000 });
    await p.fill('#transfer-domain', 'example.com');
    await p.getByRole('button', { name: "Ko'chirishni boshlash" }).click();
    await p.waitForTimeout(500);
    await p.screenshot({ path: '/out/domains-transfer.png' });
    const asksCode = (await p.locator('#transfer-code[aria-invalid=true]').count()) > 0;
    check('price list and transfer form are clear', zones >= 4 && asksCode, `zones=${zones} asksCode=${asksCode}`);
  });

  await step('sign out ends the session', async () => {
    await p.goto(E.MY + '/dashboard', { waitUntil: 'networkidle' });
    await p.locator('header button:has-text("Aziz")').first().click();
    await p.locator('button:has-text("Chiqish")').first().click();
    await p.waitForTimeout(3000);
    await p.goto(E.MY + '/dashboard', { waitUntil: 'networkidle' });
    check('sign out ends the session', new URL(p.url()).hostname === new URL(E.AUTH).hostname, p.url());
  });

  await b.close();
  fs.writeFileSync('/out/use.json', JSON.stringify(results, null, 1));
  const failed = results.filter((r) => !r.ok).length;
  console.log(`${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.log('crash', e.message); process.exit(1); });
JS
docker run --rm --network host -v "$WORK:/w" -v "$SHOTS:/out" -w /w \
  -e API="$API" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" -e LANDING="$LANDING" -e DOMAIN_LABEL="e2e-ui-$(date +%s)" \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e ONLY="${ONLY:-}" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 axe-core@4 > /dev/null 2>&1
         [ "$ONLY" = use ] || node audit.js | tail -2
         [ "$ONLY" = look ] || node use.js' < /dev/null 2>&1
