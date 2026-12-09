#!/usr/bin/env bash
# End-to-end test of ordering hosting with no domain from my.xosting.net, in a real browser:
#
#   page:     Plans -> checkout shows the free address the customer will get
#             (xs<N>.xosting.net) and each plan's sites/mail/databases; "pay" from the balance
#   hosting:  the account is created on exactly that address, the site answers on it
#   billing:  the subscription and its invoice name that address (not "xs.xosting.net")
#   end:      the account is terminated -> billing ends the subscription
#
#   deploy/tests/order-e2e.sh     (root on the ISPmanager host; SHOTS=<dir> keeps screenshots)
#
# Creates one customer (e2e-order-*@example.com) and deletes it and every record it made at
# the end, also when a step fails (KEEP=1 keeps them). The test balance is a billing
# adjustment for that customer only.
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
EMAIL="e2e-order-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"; : > "$WORK/jar"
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

echo "== customer registers, test balance"
code=$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$API/api/v1/auth/register" \
  -H "Origin: $AUTH_ORIGIN" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Order\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null  # my.xosting.net needs a confirmed e-mail
code=$(req POST /api/v1/auth/token -H 'Content-Type: application/json' \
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
    wallet._post(w, kind=WalletTransaction.Kind.ADJUSTMENT, amount=Decimal("500000"), description="order-e2e")
' < /dev/null > "$WORK/fund.log" 2>&1 || tail -3 "$WORK/fund.log"
code=$(req GET /api/v1/billing/wallet "${CH[@]}")
check "balance 500000" "200 500000" "$code $(json '.balance | tonumber | floor')"

echo "== the page offers the next numbered address"
code=$(req GET "/api/v1/hosting/accounts/availability?domain=xs.xosting.net" "${CH[@]}")
OFFER=$(json .free_subdomain)
[[ "$code $(json .available) $OFFER" =~ ^200\ true\ xs[0-9]+\.xosting\.net$ ]] \
  && ok "next free address: $OFFER" || bad "availability: $code $(cat "$WORK/body")"

echo "== order from my.xosting.net in a browser"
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
  const planCard = await p.locator('label', { hasText: 'Start' }).first().innerText();
  await p.screenshot({ path: '/out/checkout.png', fullPage: true });
  // a new account is offered the free trial first; this test pays from the balance
  await p.locator('label', { hasText: "Balansdan to'lash" }).first().click();
  await p.locator('#checkout-terms input[type=checkbox]').check();
  await p.getByRole('button', { name: /to'lash$/ }).click();
  await p.getByText('Hostingingiz tayyor!').waitFor({ timeout: 30000 });
  const success = await p.locator('main').innerText();
  await p.screenshot({ path: '/out/order-success.png' });
  console.log(JSON.stringify({ shown, specs: /3 sayt · 5 pochta · 3 baza/.test(planCard), success: success.includes(shown) }));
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
check "plan card lists sites, mail and databases" true "$(jq -r '.specs // false' <<< "$UI" 2>/dev/null)"
check "success page names the address" true "$(jq -r '.success // false' <<< "$UI" 2>/dev/null)"
if [ -n "${SHOTS:-}" ]; then cp "$WORK"/out/*.png "$SHOTS"/ 2>/dev/null || true; fi

echo "== hosting: the account is on that address"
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
check "free address = site" "$SHOWN" "$(json '.items[0].free_subdomain')"
check "panel preset" start "$($MGR -m ispmgr user | grep -o "name=$U .*" | grep -o ' preset=[^ ]*' | cut -d= -f2)"
check "the site answers on its address" 200 \
  "$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$DOMAIN:80:$PUBLIC_IP" "http://$DOMAIN/")"

echo "== billing names the address"
REF=""
for _ in $(seq 30); do  # learned from hosting.account.provisioned (beat task, every 15 s)
  req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
  REF=$(json .resource_ref)
  [ "$REF" = "$DOMAIN" ] && break
  sleep 2
done
check "subscription resource" "$DOMAIN" "$REF"

echo "== terminate -> billing ends the subscription"
"${DC[@]}" exec -T -e "ACC=$ACC" hosting-service python -c '
import asyncio, os, uuid
from types import SimpleNamespace
import redis.asyncio as aioredis
from app.config import get_settings
from app.db import create_engine, create_sessionmaker
from app.ispmanager import ISPManagerClient
from app import lifecycle
from app.models import AccountStatus, HostingAccount

async def main():
    s = get_settings()
    engine = create_engine(s)
    client = ISPManagerClient(
        s.ispmanager_url, s.ispmanager_username, s.ispmanager_password.get_secret_value(),
        timeout=s.ispmanager_timeout_seconds, verify_tls=s.ispmanager_verify_tls,
    )
    state = SimpleNamespace(settings=s, redis=aioredis.from_url(s.redis_url), ispmanager=client)
    async with create_sessionmaker(engine)() as session:
        account = await session.get(HostingAccount, uuid.UUID(os.environ["ACC"]))
        await lifecycle.transition(state, session, account, AccountStatus.TERMINATED)
    await client.aclose()
    await state.redis.aclose()
    await engine.dispose()

asyncio.run(main())
' < /dev/null > /dev/null 2>&1
SUBSTATE=""
for _ in $(seq 30); do
  req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
  SUBSTATE="$(json .status) $(json .auto_renew)"
  [ "${SUBSTATE%% *}" = cancelled ] && break
  sleep 2
done
check "subscription ended" "cancelled false" "$SUBSTATE"
check "panel user removed" no "$(id "$U" > /dev/null 2>&1 && echo yes || echo no)"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
