#!/usr/bin/env bash
# Visual and accessibility audit of my.xosting.net (both themes, desktop and phone) and of
# auth.xosting.net / xosting.net, as a signed-in customer with real data: an active hosting,
# an unpaid invoice, a pending top-up and a support ticket.
#
#   every page x {dark, light} x {1440 px, 390 px}: screenshot, browser errors, failed API
#   calls, axe-core WCAG AA checks (colour contrast included), horizontal overflow
#   the main windows (change plan, pay invoice, new ticket) in both themes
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
docker run --rm --network host -v "$WORK:/w" -v "$SHOTS:/out" -w /w \
  -e API="$API" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" -e LANDING="$LANDING" \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 axe-core@4 > /dev/null 2>&1; node audit.js' < /dev/null 2>&1 | tail -3
