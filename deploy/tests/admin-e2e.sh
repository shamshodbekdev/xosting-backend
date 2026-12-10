#!/usr/bin/env bash
# End-to-end test of the admin panel (admin.xosting.net) in a real browser, signed in as a
# temporary staff member, against real data made for the test:
#
#   every page  opens with its heading, no failed API call, no browser error (screenshot each)
#   customers   search, view, balance credit + debit by hand (overdraw refused), suspend +
#               re-activate, delete refused while services run
#   hosting     view, one-click panel login (opens ISPmanager), suspend, resume, terminate
#   orders      an unpaid order activated by recording a staff payment
#   payments    a HUMO receipt top-up approved -> balance credited
#   support     a ticket answered
#   plans       a hosting plan's limits are read-only
#   settings    the real payment configuration is shown (no secrets)
#
#   deploy/tests/admin-e2e.sh     (root on the ISPmanager host; SHOTS=<dir> keeps screenshots)
#
# Creates one staff member (role admin) and one customer (e2e-*@example.com) directly in the
# database, so no "new staff" notice goes out, and deletes both and every record they made at
# the end, also when a step fails (KEEP=1 keeps them).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
ADMIN_ORIGIN="${ADMIN_ORIGIN:-https://admin.xosting.net}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"

WORK="$(mktemp -d)"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
check() { local name="$1" want="$2" got="$3"; [ "$got" = "$want" ] && ok "$name ($got)" || bad "$name: want $want, got $got"; }
req() {  # req <origin> <method> <path> [curl args...] -> body in $WORK/body, status echoed
  local origin="$1" method="$2" path="$3"; shift 3
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$API$path" -H "Origin: $origin" "$@"
}
json() { jq -r "$1" "$WORK/body"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }

TS=$(date +%s)
EMAIL="e2e-admin-cust-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"
STAFF_EMAIL="e2e-admin-staff-$TS@example.com"; STAFF_PASSWORD="E2e-$(openssl rand -hex 12)Aa1"
USER_ID=""; STAFF_ID=""

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: customer $EMAIL, staff $STAFF_EMAIL left in place"
  else
    echo "== clean-up"
    if [ -n "$USER_ID" ]; then
      for u in $(sql hosting_db "select panel_username from hosting_accounts where user_id='$USER_ID'"); do
        if id "$u" > /dev/null 2>&1; then
          timeout 300 $MGR -m ispmgr user.delete elid="$u" > /dev/null && echo "  panel user $u deleted"
        fi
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
    fi
    for id in $USER_ID $STAFF_ID; do
      sql auth_db "begin;
        delete from token_blacklist_blacklistedtoken where token_id in
          (select id from token_blacklist_outstandingtoken where user_id='$id');
        delete from token_blacklist_outstandingtoken where user_id='$id';
        delete from accounts_user where id='$id';
        commit;" > /dev/null
    done
    local left=0
    if [ -n "$USER_ID" ]; then
      left=$(sql hosting_db "select count(*) from hosting_accounts where user_id='$USER_ID'")
      left=$((left + $(sql billing_db "select (select count(*) from billing_subscription where user_id='$USER_ID')
        + (select count(*) from billing_invoice where user_id='$USER_ID')
        + (select count(*) from billing_deposit where user_id='$USER_ID')
        + (select count(*) from billing_wallet where user_id='$USER_ID')")))
      left=$((left + $(sql support_db "select count(*) from tickets where user_id='$USER_ID'")))
    fi
    left=$((left + $(sql auth_db "select count(*) from accounts_user where email in ('$EMAIL','$STAFF_EMAIL')")))
    if [ "$left" = 0 ]; then
      echo "  test records deleted (staff, customer, orders, invoices, top-up, ticket, panel users)"
    else
      echo "  WARNING: $left test record(s) left"
    fi
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== test staff member (admin) and customer"
STAFF_ID=$("${DC[@]}" exec -T -e "E=$STAFF_EMAIL" -e "P=$STAFF_PASSWORD" auth-service python manage.py shell -c '
import os
from apps.accounts.models import Role, User
u = User.objects.create_user(os.environ["E"], os.environ["P"], first_name="E2E", last_name="Staff",
                             role=Role.ADMIN, is_staff=True, email_verified=True)
print(u.id)
' < /dev/null 2>/dev/null | tail -1)
[[ "$STAFF_ID" =~ ^[0-9a-f-]{36}$ ]] && ok "staff member created" || bad "staff member: $STAFF_ID"

code=$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$API/api/v1/auth/register" \
  -H "Origin: $AUTH_ORIGIN" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Admintest\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null  # my.xosting.net needs a confirmed e-mail
code=$(req "$MY_ORIGIN" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "customer signs in" 200 "$code"
CH=(-H "Authorization: Bearer $(json .access)")
"${DC[@]}" exec -T -e "U=$USER_ID" billing-service python manage.py shell -c '
import os
from decimal import Decimal
from django.db import transaction
from apps.billing import wallet
from apps.billing.models import WalletTransaction
with transaction.atomic():
    w = wallet._locked_wallet(os.environ["U"])
    wallet._post(w, kind=WalletTransaction.Kind.ADJUSTMENT, amount=Decimal("500000"), description="admin-e2e")
' < /dev/null > /dev/null 2>&1

echo "== customer data for staff to work on"
# A: paid hosting (for the Hosting page)
code=$(req "$MY_ORIGIN" POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-start","billing_cycle":"monthly","resource_ref":"xs.xosting.net"}')
check "order A" 201 "$code"
SUB_A=$(json .subscription.id)
code=$(req "$MY_ORIGIN" POST "/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${CH[@]}")
check "order A paid" "200 paid" "$code $(json .status)"
# B: unpaid order (staff records the payment)
code=$(req "$MY_ORIGIN" POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-start","billing_cycle":"monthly","resource_ref":"xs.xosting.net"}')
check "order B (unpaid)" 201 "$code"
SUB_B=$(json .subscription.id); INV_B=$(json .invoice.id)
# a HUMO top-up with a receipt (staff approves)
printf '\x89PNG\r\n\x1a\n' > "$WORK/receipt.png"
code=$(req "$MY_ORIGIN" POST /api/v1/billing/deposits "${CH[@]}" \
  -F amount=50000 -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png" -F comment=admin-e2e)
check "HUMO top-up with receipt" 201 "$code"
DEP=$(json '.id // .deposit.id')
# a support ticket (staff answers)
SUBJECT="E2E admin test $TS"
code=$(req "$MY_ORIGIN" POST /api/v1/support/tickets "${CH[@]}" -H 'Content-Type: application/json' \
  -d "{\"subject\":\"$SUBJECT\",\"body\":\"Salom, bu test murojaat.\"}")
check "support ticket" 201 "$code"
TICKET=$(json .id)
ACC_A=""; DOMAIN_A=""; STATUS=""
for _ in $(seq 90); do
  req "$MY_ORIGIN" GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  read -r ACC_A STATUS DOMAIN_A U_A < <(jq -r --arg s "$SUB_A" \
    '.items[] | select(.subscription_id == $s) | "\(.id) \(.status) \(.domain) \(.panel_username)"' "$WORK/body")
  [ "$STATUS" = active ] && break
  sleep 2
done
check "hosting A active" active "${STATUS:-none}"
req "$MY_ORIGIN" GET /api/v1/billing/wallet "${CH[@]}" > /dev/null
BALANCE_BEFORE=$(json '.balance | tonumber | floor')

echo "== admin panel in a browser"
cat > "$WORK/admin.js" <<'JS'
const { chromium } = require('playwright');
const E = process.env;
const results = [];
const rec = (name, ok, detail = '') => results.push({ name, ok: !!ok, detail: String(detail).slice(0, 300) });

(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: 1440, height: 1000 } });
  const p = await ctx.newPage();
  let apiFailures = [], consoleErrors = [];
  p.on('response', (r) => {
    if (r.url().startsWith(E.API) && r.status() >= 400 && r.request().method() !== 'OPTIONS')
      apiFailures.push(`${r.status()} ${r.request().method()} ${r.url().replace(E.API, '')}`);
  });
  p.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text()); });
  p.on('pageerror', (e) => consoleErrors.push(e.message));
  const reset = () => { apiFailures = []; consoleErrors = []; };
  const toast = (text) => p.getByText(text, { exact: false }).first().waitFor({ timeout: 20000 });
  const dialog = () => p.locator('dialog[open]').last();
  const step = async (name, fn) => {
    try { await fn(); rec(name, true); }
    catch (e) {
      rec(name, false, e.message.split('\n')[0]);
      await p.screenshot({ path: `/out/fail-${name.replace(/[^a-z0-9]+/gi, '-')}.png` }).catch(() => {});
      await p.keyboard.press('Escape').catch(() => {});
    }
  };
  const search = async (text) => {
    const box = p.getByRole('searchbox').or(p.locator('input[type=search]')).or(p.getByPlaceholder(/qidirish|Faktura raqami/i)).first();
    await box.fill(text);
  };
  const row = (text) => p.locator('tbody tr', { hasText: text });

  // ---- sign in
  await step('login', async () => {
    await p.goto(E.ADMIN + '/login', { waitUntil: 'networkidle' });
    await p.fill('input[type=email]', E.STAFF_EMAIL);
    await p.fill('input[type=password]', E.STAFF_PASSWORD);
    await p.click('button[type=submit]');
    await p.waitForURL(/\/dashboard/, { timeout: 30000 });
  });

  // ---- every page
  const pages = [
    ['dashboard', '/dashboard', /Xayrli|Assalomu|Salom|Dashboard/],
    ['analytics', '/dashboard/analytics', /Statistika/],
    ['customers', '/dashboard/customers', /Mijozlar/],
    ['plans', '/dashboard/plans', /tariflar/i],
    ['orders', '/dashboard/orders', /Buyurtmalar/],
    ['hosting', '/dashboard/hosting', /Hostinglar/],
    ['domains', '/dashboard/domains', /Domenlar/],
    ['invoices', '/dashboard/invoices', /Hisob-fakturalar/],
    ['payments', '/dashboard/payments', /To'lovlarni tasdiqlash/i],
    ['chat', '/dashboard/chat', /Live chat/i],
    ['support', '/dashboard/support', /Qo'llab-quvvatlash/],
    ['admins', '/dashboard/admins', /Adminlar/],
    ['settings', '/dashboard/settings', /Sozlamalar/],
  ];
  for (const [name, path, heading] of pages) {
    await step(`page ${name}`, async () => {
      reset();
      await p.goto(E.ADMIN + path, { waitUntil: 'networkidle' });
      await p.getByRole('heading', { level: 1 }).filter({ hasText: heading }).first().waitFor({ timeout: 15000 });
      await p.waitForTimeout(1500);
      await p.screenshot({ path: `/out/page-${name}.png`, fullPage: true });
      const errs = consoleErrors.filter((t) => !/favicon|Download the React DevTools/i.test(t));
      if (apiFailures.length) throw new Error('API: ' + apiFailures.join('; '));
      if (errs.length) throw new Error('console: ' + errs.join('; '));
    });
  }

  // ---- settings show the real configuration
  await step('settings show CHECKOUT.UZ and HUMO', async () => {
    await p.goto(E.ADMIN + '/dashboard/settings', { waitUntil: 'networkidle' });
    await p.getByText('CHECKOUT.UZ').first().waitFor({ timeout: 15000 });
    await p.getByText(/HUMO kartaga o'tkazma/).first().waitFor({ timeout: 15000 });
    if (await p.getByRole('button', { name: /Saqlash/ }).count()) throw new Error('a save button is still there');
  });

  // ---- domains: a price typed by staff reaches customers, clearing it restores the formula
  await step('domains: manual price is published and reverted', async () => {
    const publicPrice = async (tld) => {
      const r = await fetch(E.API + '/api/v1/domains/tlds');
      return ((await r.json()).find((z) => z.tld === tld) || {}).register;
    };
    const before = await publicPrice('io');
    await p.goto(E.ADMIN + '/dashboard/domains', { waitUntil: 'networkidle' });
    await p.getByRole('tab', { name: /Narxlar/ }).click();
    const ioRow = () => p.locator('tr, [role=row], li').filter({ hasText: '.io' }).first();
    await ioRow().waitFor({ timeout: 15000 });
    const edit = async (value) => {
      await ioRow().getByRole('button', { name: 'Tahrirlash' }).click();
      await dialog().getByLabel(/Ro'yxatdan o'tkazish, so'm/).fill(value);
      await dialog().getByRole('button', { name: 'Saqlash' }).click();
      await p.getByText('.io saqlandi').first().waitFor({ timeout: 15000 });
    };
    try {
      await edit('777000');
      const changed = await publicPrice('io');
      if (changed !== '777000') throw new Error(`public price ${changed}, expected 777000`);
    } finally {
      await p.keyboard.press('Escape').catch(() => {});
      await edit('');
    }
    const after = await publicPrice('io');
    if (after !== before) throw new Error(`price not restored: ${before} -> ${after}`);
    await p.getByRole('tab', { name: /Sozlamalar/ }).click();
    await p.getByText(/Ulanmagan/).first().waitFor({ timeout: 10000 });
    await p.getByRole('tab', { name: /Buyurtmalar/ }).click();
    await p.getByRole('table').first().waitFor({ timeout: 10000 });
  });

  // ---- customers
  await step('customers: search and view', async () => {
    await p.goto(E.ADMIN + '/dashboard/customers', { waitUntil: 'networkidle' });
    await search(E.EMAIL);
    await row(E.EMAIL).first().waitFor({ timeout: 15000 });
    await row(E.EMAIL).first().getByRole('button', { name: "Ko'rish" }).click();
    await dialog().getByText(E.EMAIL).first().waitFor({ timeout: 10000 });
    await p.keyboard.press('Escape');
  });
  await step('customers: search by client ID (XN-..., short, UUID)', async () => {
    const code = 'XN-' + E.USER_ID.replace(/-/g, '').slice(0, 6).toUpperCase();
    for (const q of [code, code.slice(3).toLowerCase(), 'xn ' + code.slice(3), E.USER_ID]) {
      await search(q);
      await row(E.EMAIL).first().waitFor({ timeout: 5000 });
      if ((await p.locator('tbody tr').count()) !== 1) throw new Error(`"${q}" lists more than the customer`);
      await row(E.EMAIL).first().getByText(code).waitFor({ timeout: 5000 }); // the ID is shown
    }
    await search(E.EMAIL);
  });
  await step('customers: delete refused while services run', async () => {
    await row(E.EMAIL).first().getByRole('button', { name: "O'chirish" }).click();
    await dialog().getByRole('button', { name: /Ha, o'chirish/ }).click();
    await toast("Avval mijoz xizmatlarini to'xtating");
  });
  await step('customers: balance credit, overdraw refused, debit', async () => {
    await p.keyboard.press('Escape').catch(() => {});
    await row(E.EMAIL).first().getByRole('button', { name: 'Balans', exact: true }).click();
    const d = dialog();
    await d.getByText('Balans tarixi').waitFor({ timeout: 10000 });
    const amount = d.getByLabel(/Summa/), reason = d.getByLabel(/Sabab/);
    await amount.fill('12000');
    await reason.fill('admin-e2e bonus');
    await d.getByRole('button', { name: 'Davom etish' }).click();
    await d.getByRole('button', { name: /Ha, balansni to'ldirish/ }).click();
    await toast("Balans to'ldirildi");
    await d.getByText('admin-e2e bonus').first().waitFor({ timeout: 10000 }); // in the history
    await d.getByRole('radio', { name: 'Yechib olish' }).click();
    await amount.fill('90000000');
    await reason.fill('admin-e2e too much');
    await d.getByRole('button', { name: 'Davom etish' }).click();
    await d.getByText(/noldan pastga tushmaydi|dan oshmasin/).first().waitFor({ timeout: 5000 });
    await amount.fill('2000');
    await reason.fill('admin-e2e correction');
    await d.getByRole('button', { name: 'Davom etish' }).click();
    await d.getByRole('button', { name: /Ha, balansdan yechish/ }).click();
    await toast('Balansdan yechildi');
    await d.getByText('admin-e2e correction').first().waitFor({ timeout: 10000 });
    await p.keyboard.press('Escape');
  });

  // ---- hosting
  await step('hosting: listed with the customer', async () => {
    await p.goto(E.ADMIN + '/dashboard/hosting', { waitUntil: 'networkidle' });
    await search(E.DOMAIN_A);
    await row(E.DOMAIN_A).first().waitFor({ timeout: 15000 });
    const text = await row(E.DOMAIN_A).first().innerText();
    if (!/E2E Admintest/.test(text) || !/Faol/.test(text)) throw new Error(text);
  });
  await step('hosting: details', async () => {
    await row(E.DOMAIN_A).first().getByRole('button', { name: 'Batafsil' }).click();
    await dialog().getByText(E.PANEL_USER).first().waitFor({ timeout: 10000 });
    await p.keyboard.press('Escape');
  });
  await step('hosting: panel login opens ISPmanager', async () => {
    const [popup] = await Promise.all([
      ctx.waitForEvent('page', { timeout: 20000 }),
      row(E.DOMAIN_A).first().getByRole('button', { name: 'Panelga kirish' }).click(),
    ]);
    await popup.waitForURL(/isp\.xosting\.net/, { timeout: 30000 });
    await popup.waitForLoadState('load').catch(() => {});
    await popup.waitForTimeout(3000);
    await popup.screenshot({ path: '/out/hosting-panel-login.png' });
    const html = await popup.content();
    await popup.close();
    if (/func=auth|logon|Kirish|login-form/i.test(html) && !/E2E|xs\d+\.xosting\.net|ispmgr/i.test(html))
      throw new Error('the panel shows its login form');
  });
  await step('hosting: suspend', async () => {
    await row(E.DOMAIN_A).first().getByRole('button', { name: "To'xtatish" }).click();
    await dialog().getByRole('button', { name: "To'xtatish", exact: true }).click();
    await toast('Hosting to\'xtatildi');
    await row(E.DOMAIN_A).first().getByText("To'xtatilgan").waitFor({ timeout: 20000 });
  });
  await step('hosting: resume', async () => {
    await row(E.DOMAIN_A).first().getByRole('button', { name: 'Qayta yoqish' }).click();
    await dialog().getByRole('button', { name: 'Qayta yoqish', exact: true }).click();
    await toast('Hosting qayta yoqildi');
    await row(E.DOMAIN_A).first().getByText('Faol').waitFor({ timeout: 20000 });
  });

  // ---- orders: record a staff payment for the unpaid order
  await step('orders: unpaid order activated', async () => {
    await p.goto(E.ADMIN + '/dashboard/orders', { waitUntil: 'networkidle' });
    await search('E2E Admintest');
    const pending = p.locator('tbody tr', { hasText: 'E2E Admintest' }).filter({ hasText: 'Kutilmoqda' }).first();
    await pending.waitFor({ timeout: 15000 });
    await pending.getByRole('button', { name: "Holatni o'zgartirish" }).click();
    await dialog().getByLabel('Yangi holat').selectOption('active');
    await dialog().getByRole('button', { name: 'Saqlash' }).click();
    await toast('Buyurtma holati yangilandi');
  });

  // ---- payments: approve the receipt top-up
  await step('payments: receipt top-up approved', async () => {
    await p.goto(E.ADMIN + '/dashboard/payments', { waitUntil: 'networkidle' });
    const r = p.locator('tbody tr', { hasText: 'E2E Admintest' }).first();
    await r.waitFor({ timeout: 15000 });
    await r.getByRole('button', { name: /Chekni ko'rish|Ko'rish/ }).click();
    await dialog().getByRole('button', { name: /^Tasdiqlash$/ }).click();
    await p.waitForTimeout(1500);
    await p.screenshot({ path: '/out/payments-approved.png' });
  });

  // ---- support: answer the ticket
  await step('support: ticket answered', async () => {
    await p.goto(E.ADMIN + '/dashboard/support', { waitUntil: 'networkidle' });
    await search(E.SUBJECT);
    const r = p.locator('tbody tr', { hasText: E.SUBJECT }).first();
    await r.waitFor({ timeout: 15000 });
    await r.getByRole('button', { name: "Ko'rish" }).click();
    await dialog().getByPlaceholder('Mijozga javobingiz...').fill('Assalomu alaykum! Bu xodim javobi (test).');
    await dialog().getByRole('button', { name: 'Yuborish' }).click();
    await dialog().getByText('Bu xodim javobi (test)').first().waitFor({ timeout: 15000 });
    await p.keyboard.press('Escape');
  });

  // ---- plans: limits are read-only
  await step('plans: hosting limits read-only', async () => {
    await p.goto(E.ADMIN + '/dashboard/plans', { waitUntil: 'networkidle' });
    await p.getByRole('button', { name: 'Tahrirlash' }).first().click();
    const disk = dialog().getByLabel(/Disk hajmi/);
    await disk.waitFor({ timeout: 10000 });
    if (!(await disk.isDisabled())) throw new Error('disk field is editable');
    if (!(await dialog().getByLabel('Maksimal saytlar').isDisabled())) throw new Error('sites field is editable');
    await dialog().getByText('ISPmanager presetidan').first().waitFor({ timeout: 5000 });
    await p.keyboard.press('Escape');
  });

  // ---- invoices list this customer's invoices
  await step('invoices: customer invoices listed', async () => {
    await p.goto(E.ADMIN + '/dashboard/invoices', { waitUntil: 'networkidle' });
    await search('E2E Admintest');
    await p.locator('tbody tr', { hasText: 'E2E Admintest' }).first().waitFor({ timeout: 15000 });
  });

  // ---- customers: suspend and re-activate
  await step('customers: suspend and activate', async () => {
    await p.goto(E.ADMIN + '/dashboard/customers', { waitUntil: 'networkidle' });
    await search(E.EMAIL);
    await row(E.EMAIL).first().getByRole('button', { name: "To'xtatish" }).click();
    await row(E.EMAIL).first().getByRole('button', { name: 'Faollashtirish' }).waitFor({ timeout: 15000 });
    await row(E.EMAIL).first().getByRole('button', { name: 'Faollashtirish' }).click();
    await row(E.EMAIL).first().getByRole('button', { name: "To'xtatish" }).waitFor({ timeout: 15000 });
  });

  // ---- hosting: terminate
  await step('hosting: terminate', async () => {
    await p.goto(E.ADMIN + '/dashboard/hosting', { waitUntil: 'networkidle' });
    await search(E.DOMAIN_A);
    await row(E.DOMAIN_A).first().getByRole('button', { name: "O'chirish" }).click();
    await dialog().getByRole('button', { name: "O'chirish", exact: true }).click();
    await toast("Hosting o'chirildi");
    await row(E.DOMAIN_A).first().getByText("O'chirilgan").waitFor({ timeout: 60000 });
  });

  await b.close();
  console.log(JSON.stringify(results));
})().catch((e) => { console.log(JSON.stringify([...results, { name: 'script', ok: false, detail: e.message.slice(0, 300) }])); process.exit(1); });
JS
mkdir -p "$WORK/out"
docker run --rm --network host -v "$WORK:/w" -v "$WORK/out:/out" -w /w \
  -e API="$API" -e ADMIN="$ADMIN_ORIGIN" -e STAFF_EMAIL="$STAFF_EMAIL" -e STAFF_PASSWORD="$STAFF_PASSWORD" \
  -e EMAIL="$EMAIL" -e USER_ID="$USER_ID" -e DOMAIN_A="$DOMAIN_A" -e PANEL_USER="$U_A" -e SUBJECT="$SUBJECT" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 > /dev/null 2>&1; node admin.js' < /dev/null > "$WORK/ui.out" 2>&1
UI=$(tail -1 "$WORK/ui.out")
if jq -e 'type == "array"' <<< "$UI" > /dev/null 2>&1; then
  while IFS=$'\t' read -r okv name detail; do
    if [ "$okv" = true ]; then ok "ui: $name"; else bad "ui: $name — $detail"; fi
  done < <(jq -r '.[] | [(.ok|tostring), .name, .detail] | @tsv' <<< "$UI")
else
  bad "browser run: $(tail -5 "$WORK/ui.out")"
fi
if [ -n "${SHOTS:-}" ]; then cp "$WORK"/out/*.png "$SHOTS"/ 2>/dev/null || true; fi

echo "== staff on my.xosting.net see only their own records"
code=$(req "$MY_ORIGIN" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$STAFF_EMAIL\",\"password\":\"$STAFF_PASSWORD\",\"client\":\"customer\"}")
check "staff signs in to the dashboard" 200 "$code"
SH=(-H "Authorization: Bearer $(json .access)")
for path in billing/subscriptions billing/invoices billing/deposits hosting/accounts support/tickets domains; do
  req "$MY_ORIGIN" GET "/api/v1/$path" "${SH[@]}" > /dev/null
  # the new staff member owns nothing, so anything listed belongs to someone else
  check "dashboard list $path is empty for staff" 0 "$(jq '(if type == "array" then . else (.results // .items) end) | length' "$WORK/body")"
done
for path in billing/subscriptions hosting/accounts support/tickets; do
  req "$ADMIN_ORIGIN" GET "/api/v1/$path?scope=all&limit=100" "${SH[@]}" > /dev/null
  check "admin list $path (scope=all) shows the customer" true \
    "$(jq --arg u "$USER_ID" '[(if type == "array" then . else (.results // .items) end)[] | select(.user_id == $u)] | length > 0' "$WORK/body")"
done

echo "== the backend agrees"
req "$ADMIN_ORIGIN" GET "/api/v1/billing/invoices/$INV_B" "${CH[@]}" > /dev/null
check "order B invoice paid by staff" paid "$(json .status)"
check "order B active" active "$(sql billing_db "select status from billing_subscription where id='$SUB_B'")"
check "top-up approved" approved "$(sql billing_db "select status from billing_deposit where id='$DEP'")"
check "balance: +50000 top-up, +12000 and -2000 by hand" "$((BALANCE_BEFORE + 60000))" \
  "$(sql billing_db "select floor(balance)::int from billing_wallet where user_id='$USER_ID'")"
check "manual adjustments in the ledger, signed by the staff member" \
  "12000.00 admin-e2e bonus|-2000.00 admin-e2e correction" \
  "$(sql billing_db "select string_agg(amount || ' ' || description, '|' order by created_at)
    from billing_wallettransaction where user_id='$USER_ID' and kind='adjustment' and created_by='$STAFF_ID'")"
code=$(req "$MY_ORIGIN" POST "/api/v1/billing/wallets/$USER_ID/adjust" "${CH[@]}" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: e2e-customer' -d '{"direction":"credit","amount":"1000","reason":"self"}')
check "a customer cannot adjust a balance" 403 "$code"
check "ticket has the staff answer" 1 \
  "$(sql support_db "select count(*) from ticket_messages where ticket_id='$TICKET' and author_role='staff'")"
check "customer active again" t "$(sql auth_db "select is_active from accounts_user where id='$USER_ID'")"
check "hosting A terminated" terminated "$(sql hosting_db "select status from hosting_accounts where id='$ACC_A'")"
check "panel user A removed" no "$(id "$U_A" > /dev/null 2>&1 && echo yes || echo no)"
SUBSTATE=""
for _ in $(seq 30); do
  SUBSTATE=$(sql billing_db "select status || ' ' || auto_renew from billing_subscription where id='$SUB_A'")
  [ "${SUBSTATE%% *}" = cancelled ] && break
  sleep 2
done
check "subscription A ended" "cancelled false" "$SUBSTATE"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
