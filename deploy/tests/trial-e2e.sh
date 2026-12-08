#!/usr/bin/env bash
# Free trial of the first hosting order, end to end on the live stack:
#   a new customer (no money) opens the checkout -> "24 soat bepul" is chosen -> starts it;
#   the hosting account is created without an invoice; a second trial is refused;
#   when the 24 hours are up the account is suspended and one invoice is issued.
# Everything it creates (customer, subscription, invoice, panel user) is deleted at the end
# (KEEP=1 keeps it). SHOTS=dir copies the screenshots there.
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
PUBLIC_IP="${PUBLIC_IP:-82.23.250.213}"

WORK="$(mktemp -d)"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
check() { local name="$1" want="$2" got="$3"; [ "$got" = "$want" ] && ok "$name ($got)" || bad "$name: want $want, got $got"; }
req() {  # req <method> <path> [curl args...] -> body in $WORK/body, status echoed
  local method="$1" path="$2"; shift 2
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$API$path" \
    -H "Origin: $MY_ORIGIN" -b "$WORK/jar" -c "$WORK/jar" "$@"
}
json() { jq -r "$1" "$WORK/body"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }

TS=$(date +%s)
EMAIL="e2e-trial-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"; : > "$WORK/jar"
USER_ID=""

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: customer $EMAIL ($USER_ID) left in place"
  elif [ -n "$USER_ID" ]; then
    echo "== clean-up"
    for u in $(sql hosting_db "select panel_username from hosting_accounts where user_id='$USER_ID'"); do
      if id "$u" > /dev/null 2>&1; then
        timeout 300 $MGR -m ispmgr user.delete elid="$u" > /dev/null && echo "  panel user $u deleted"
      fi
    done
    sql hosting_db "delete from hosting_accounts where user_id='$USER_ID'" > /dev/null
    sql billing_db "begin;
      delete from billing_wallettransaction where user_id='$USER_ID';
      delete from billing_payment where user_id='$USER_ID';
      delete from billing_invoiceline where invoice_id in (select id from billing_invoice where user_id='$USER_ID');
      delete from billing_invoice where user_id='$USER_ID';
      delete from billing_subscription where user_id='$USER_ID';
      delete from billing_wallet where user_id='$USER_ID';
      commit;" > /dev/null
    sql auth_db "begin;
      delete from accounts_emailcode where user_id='$USER_ID';
      delete from token_blacklist_blacklistedtoken where token_id in
        (select id from token_blacklist_outstandingtoken where user_id='$USER_ID');
      delete from token_blacklist_outstandingtoken where user_id='$USER_ID';
      delete from accounts_user where id='$USER_ID';
      commit;" > /dev/null
    local left
    left=$(sql hosting_db "select count(*) from hosting_accounts where user_id='$USER_ID'")
    left=$((left + $(sql billing_db "select (select count(*) from billing_subscription where user_id='$USER_ID')
      + (select count(*) from billing_invoice where user_id='$USER_ID')
      + (select count(*) from billing_wallet where user_id='$USER_ID')")))
    left=$((left + $(sql auth_db "select count(*) from accounts_user where email='$EMAIL'")))
    if [ "$left" = 0 ]; then
      echo "  test records deleted (customer, order, invoices, wallet, panel user)"
    else
      echo "  WARNING: $left test record(s) left"
    fi
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== new customer: no money, first hosting order"
code=$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$API/api/v1/auth/register" \
  -H "Origin: $AUTH_ORIGIN" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Trial\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
# the trial needs a confirmed e-mail (deploy/tests/verify-e2e.sh tests the code itself)
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null
code=$(req POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "customer signs in" 200 "$code"
CH=(-H "Authorization: Bearer $(json .access)")
code=$(req GET /api/v1/billing/subscriptions/trial "${CH[@]}")
check "trial offered" "200 true ok 24" "$code $(json .eligible) $(json .reason) $(json .hours)"

echo "== checkout in a browser: the trial is chosen, nothing to pay"
cat > "$WORK/ui.js" <<'JS'
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 1000 } });
  const next = encodeURIComponent(process.env.MY + '/dashboard/plans');
  await p.goto(process.env.AUTH + '/?next=' + next, { waitUntil: 'networkidle' });
  await p.fill('input[type=email]', process.env.EMAIL);
  await p.fill('input[type=password]', process.env.PASSWORD);
  await p.click('button[type=submit]');
  await p.waitForURL((u) => new URL(u).hostname === new URL(process.env.MY).hostname, { timeout: 30000 });
  await p.goto(process.env.MY + '/dashboard/plans/checkout?plan=start&cycle=monthly', { waitUntil: 'networkidle' });
  const address = p.locator('#checkout-domain .font-mono');
  await address.getByText(/^xs\d+\.xosting\.net$/).waitFor({ timeout: 20000 });
  const shown = (await address.innerText()).trim();
  const option = p.locator('label', { hasText: '24 soat bepul sinab ko' }).first();
  await option.waitFor({ timeout: 15000 });
  const chosen = await option.locator('input').isChecked();
  const button = p.getByRole('button', { name: 'Bepul boshlash' });
  const free = await button.isEnabled();
  await p.screenshot({ path: '/out/trial-checkout.png', fullPage: true });
  await p.locator('#checkout-terms input[type=checkbox]').check();
  await button.click();
  await p.getByText('Bepul sinov boshlandi!').waitFor({ timeout: 30000 });
  await p.screenshot({ path: '/out/trial-success.png' });
  await p.goto(process.env.MY + '/dashboard/services', { waitUntil: 'networkidle' });
  const banner = p.getByText(/^Bepul sinov: .* gacha/);
  await banner.waitFor({ timeout: 20000 });
  await p.screenshot({ path: '/out/trial-services.png', fullPage: true });
  await p.goto(process.env.MY + '/dashboard/plans/checkout?plan=start&cycle=monthly', { waitUntil: 'networkidle' });
  await p.getByRole('button', { name: /to'lash$|Buyurtma/ }).first().waitFor({ timeout: 20000 });
  const again = await p.locator('label', { hasText: '24 soat bepul sinab ko' }).count();
  console.log(JSON.stringify({ shown, chosen, free, banner: true, again }));
  await b.close();
})().catch((e) => { console.log(JSON.stringify({ error: e.message.slice(0, 400) })); process.exit(1); });
JS
mkdir -p "$WORK/out"
docker run --rm --network host -v "$WORK:/w" -v "$WORK/out:/out" -w /w \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 > /dev/null 2>&1; node ui.js' < /dev/null > "$WORK/ui.out" 2>&1
UI=$(tail -1 "$WORK/ui.out")
SHOWN=$(jq -r '.shown // empty' <<< "$UI" 2>/dev/null)
[[ "$SHOWN" =~ ^xs[0-9]+\.xosting\.net$ ]] && ok "checkout shows the free address $SHOWN" || bad "checkout: $UI"
check "trial chosen by default" true "$(jq -r '.chosen // false' <<< "$UI" 2>/dev/null)"
check "start button needs no money" true "$(jq -r '.free // false' <<< "$UI" 2>/dev/null)"
check "services page shows when the trial ends" true "$(jq -r '.banner // false' <<< "$UI" 2>/dev/null)"
check "trial not offered a second time" 0 "$(jq -r '.again // "x"' <<< "$UI" 2>/dev/null)"
if [ -n "${SHOTS:-}" ]; then cp "$WORK"/out/*.png "$SHOTS"/ 2>/dev/null || true; fi

echo "== hosting is created without paying"
STATUS=""; ACC=""; U=""; DOMAIN=""; SUB=""
for _ in $(seq 90); do
  req GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  read -r ACC STATUS U DOMAIN SUB < <(jq -r \
    '.items[0] | "\(.id) \(.status) \(.panel_username) \(.domain) \(.subscription_id)"' "$WORK/body")
  if [ "$STATUS" = active ] || [ "$STATUS" = failed ]; then break; fi
  sleep 2
done
check "account provisioned" active "${STATUS:-none}"
check "account address = the one shown" "$SHOWN" "$DOMAIN"
check "the site answers on its address" 200 \
  "$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$DOMAIN:80:$PUBLIC_IP" "http://$DOMAIN/")"
req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
check "subscription is an active trial" "active true null" "$(json .status) $(json .is_trial) $(json .open_invoice)"
check "no invoice" 0 "$(sql billing_db "select count(*) from billing_invoice where user_id='$USER_ID'")"
HOURS=$(sql billing_db "select round(extract(epoch from current_period_end - now())/3600) from billing_subscription where id='$SUB'")
check "ends in 24 hours" 24 "$HOURS"

echo "== one per account"
code=$(req POST /api/v1/billing/subscriptions/trial "${CH[@]}" -H 'Content-Type: application/json' -d '{"plan_code":"hosting-start"}')
check "second trial refused" "409 used" "$code $(json '.. | .reason? // empty' | head -1)"

echo "== 24 hours later: paused and invoiced"
"${DC[@]}" exec -T billing-service python manage.py shell -c '
from datetime import timedelta
from django.utils import timezone
from apps.billing import services
print(services.end_trials(now=timezone.now() + timedelta(hours=25)))
' < /dev/null > /dev/null 2>&1
for _ in $(seq 60); do
  req GET "/api/v1/hosting/accounts/$ACC" "${CH[@]}" > /dev/null
  [ "$(json .status)" = suspended ] && break
  sleep 2
done
check "hosting suspended" suspended "$(json .status)"
req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
check "subscription suspended with an open invoice" "suspended true" "$(json .status) $( [ "$(json .open_invoice)" != null ] && echo true || echo false)"
check "invoice is the plan price" "1 open" "$(sql billing_db "select count(*)||' '||min(status) from billing_invoice where user_id='$USER_ID'")"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
