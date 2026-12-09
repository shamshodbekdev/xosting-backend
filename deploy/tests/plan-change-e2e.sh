#!/usr/bin/env bash
# End-to-end test of hosting plan changes and of ending a terminated account's billing,
# through the public HTTPS API exactly as my.xosting.net calls it, against the real panel:
#
#   upgrade:    start -> business: prorated "change" invoice, paid from the balance ->
#               the ISPmanager account moves to the business preset (disk quota, sites,
#               mail, databases, CloudLinux CPU/RAM limits)
#   downgrade:  blocked with the list of problems while the account uses more than the
#               start plan allows (4 sites, start allows 3); allowed once it fits -> back on the
#               start preset at once and the difference credited to the balance
#   terminate:  the account is terminated as staff does it -> billing ends the
#               subscription (cancelled, no renewal, nothing left to pay)
#   page:       my.xosting.net "Change plan" window shows the quote (headless browser)
#
#   deploy/tests/plan-change-e2e.sh     (root on the ISPmanager host)
#
# Creates one customer (e2e-plan-*@example.com) and deletes it and every record it made at
# the end, also when a step fails (KEEP=1 keeps them for debugging). The test balance is a
# billing adjustment for that customer only.
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"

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
preset_of() { $MGR -m ispmgr user | grep -o "name=$1 .*" | grep -o ' preset=[^ ]*' | cut -d= -f2; }
user_limit() { $MGR -m ispmgr user.edit elid="$1" | tr ' ' '\n' | sed -n "s/^$2=//p" | head -1; }
sites_of() { $MGR -m ispmgr -o json webdomain su="$1" | jq '.doc.elem | length'; }

TS=$(date +%s)
EMAIL="e2e-plan-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"; : > "$WORK/jar"
USER_ID=""; U=""

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: customer $EMAIL ($USER_ID) left in place"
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
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== customer registers and signs in (auth.xosting.net / my.xosting.net)"
code=$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$API/api/v1/auth/register" \
  -H "Origin: $AUTH_ORIGIN" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Plan\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null  # my.xosting.net needs a confirmed e-mail
code=$(req POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "customer signs in" 200 "$code"
CH=(-H "Authorization: Bearer $(json .access)")

echo "== test balance and a start order, paid from the balance"
"${DC[@]}" exec -T -e "U=$USER_ID" billing-service python manage.py shell -c '
import os
from decimal import Decimal
from apps.billing import wallet
from django.db import transaction
from apps.billing.models import WalletTransaction
with transaction.atomic():
    w = wallet._locked_wallet(os.environ["U"])
    wallet._post(w, kind=WalletTransaction.Kind.ADJUSTMENT, amount=Decimal("500000"), description="plan-change-e2e")
' < /dev/null > "$WORK/fund.log" 2>&1 || tail -3 "$WORK/fund.log"
code=$(req GET /api/v1/billing/wallet "${CH[@]}")
check "balance 500000" "200 500000" "$code $(json '.balance | tonumber | floor')"
code=$(req POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
  -d "{\"plan_code\":\"hosting-start\",\"billing_cycle\":\"monthly\",\"resource_ref\":\"e2eplan$TS.xosting.net\"}")
check "order hosting-start" 201 "$code"
SUB=$(json .subscription.id)
code=$(req POST "/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${CH[@]}")
check "pay from balance" "200 paid" "$code $(json .status)"
STATUS=""; ACC=""
for _ in $(seq 90); do
  req GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  read -r ACC STATUS U < <(jq -r --arg s "$SUB" \
    '.items[] | select(.subscription_id == $s) | "\(.id) \(.status) \(.panel_username)"' "$WORK/body")
  if [ "$STATUS" = active ] || [ "$STATUS" = failed ]; then break; fi
  sleep 2
done
check "account provisioned" active "${STATUS:-none}"
check "panel preset" start "$(preset_of "$U")"

echo "== upgrade start -> business"
code=$(req GET "/api/v1/billing/subscriptions/$SUB/change-plan?plan_code=hosting-business" "${CH[@]}")
check "quote" "200 upgrade true" "$code $(json .quote.direction) $(json .quote.fits)"
AMOUNT=$(json '.quote.amount | tonumber')
if [ "$AMOUNT" -gt 0 ]; then
  ok "prorated amount to pay: $AMOUNT UZS ($(json .quote.days_left) days left)"
else
  bad "amount $AMOUNT"
fi
code=$(req POST "/api/v1/billing/subscriptions/$SUB/change-plan" "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-business"}')
check "change requested" "200 change $AMOUNT.00 hosting-start hosting-business" \
  "$code $(json .invoice.kind) $(json '.invoice.total | tonumber') $(json .subscription.plan.code) $(json .subscription.pending_plan)"
check "panel unchanged before payment" start "$(preset_of "$U")"
code=$(req POST "/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${CH[@]}")
check "upgrade invoice paid" "200 paid" "$code $(json .status)"
for _ in $(seq 60); do [ "$(preset_of "$U")" = business ] && break; sleep 2; done
check "panel preset" business "$(preset_of "$U")"
check "disk quota 25 GB" 25600 "$(user_limit "$U" limit_quota)"
check "sites 10" 10 "$(user_limit "$U" limit_webdomains)"
check "databases 10" 10 "$(user_limit "$U" limit_db)"
check "CPU 125%" 125 "$(user_limit "$U" limit_cl_cpu)"
check "RAM 1536 MB" 1536 "$(user_limit "$U" limit_cl_pmem)"
check "LVE CPU applied" 125 "$(lvectl list-user 2>/dev/null | awk -v u="$U" '$1==u{print $2}' | head -1)"
PLAN=""
for _ in $(seq 30); do  # recorded after the panel change and the inode limit
  req GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  PLAN=$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .plan_code' "$WORK/body")
  [ "$PLAN" = hosting-business ] && break
  sleep 2
done
check "hosting account plan" hosting-business "$PLAN"
req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
check "subscription plan" "hosting-business null" "$(json .plan.code) $(json .pending_plan)"

echo "== downgrade business -> start: blocked while it does not fit"
# start allows 3 sites: 3 more make 4
EXTRAS=(); for n in 2 3 4; do EXTRAS+=("e2eplan$TS-$n.example.com"); done
for extra in "${EXTRAS[@]}"; do
  $MGR -m ispmgr webdomain.edit su="$U" sok=ok name="$extra" aliases="" owner="$U" \
    email="webmaster@$extra" > /dev/null 2>&1
done
check "4 sites in the panel" 4 "$(sites_of "$U")"
code=$(req GET "/api/v1/billing/subscriptions/$SUB/change-plan?plan_code=hosting-start" "${CH[@]}")
check "quote says it does not fit" "200 false sites 4 3" \
  "$code $(json .quote.fits) $(json '.quote.problems[0].resource') $(json '.quote.problems[0].used') $(json '.quote.problems[0].limit')"
code=$(req POST "/api/v1/billing/subscriptions/$SUB/change-plan" "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-start"}')
check "downgrade refused" "409 plan_does_not_fit sites" \
  "$code $(json .error.code) $(json '.error.details.problems[0].resource')"
check "panel still business" business "$(preset_of "$U")"

echo "== page: the change-plan window shows the quote (my.xosting.net)"
cat > "$WORK/ui.js" <<'JS'
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 } });
  const next = encodeURIComponent(process.env.MY + '/dashboard/services');
  await p.goto(process.env.AUTH + '/?next=' + next, { waitUntil: 'networkidle' });
  await p.fill('input[type=email]', process.env.EMAIL);
  await p.fill('input[type=password]', process.env.PASSWORD);
  await p.click('button[type=submit]');
  await p.waitForURL((u) => new URL(u).hostname === new URL(process.env.MY).hostname, { timeout: 30000 });
  await p.goto(process.env.MY + '/dashboard/services', { waitUntil: 'load' });
  await p.getByRole('button', { name: "Tarifni o'zgartirish" }).first().click();
  await p.getByRole('radio', { name: /Start/ }).click();
  await p.getByText("Bu tarifga o'tib bo'lmaydi").waitFor({ timeout: 20000 });
  const blocked = await p.getByRole('dialog').innerText();
  await p.screenshot({ path: '/out/change-plan-blocked.png' });
  await p.getByRole('radio', { name: /Premium/ }).click();
  await p.getByText("Hozir to'lanadi").waitFor({ timeout: 20000 });
  await p.screenshot({ path: '/out/change-plan-upgrade.png' });
  const confirm = await p.getByRole('button', { name: /to'lash$/ }).innerText();
  console.log(JSON.stringify({ blocked: /Saytlar/.test(blocked), confirm }));
  await b.close();
})().catch((e) => { console.log(JSON.stringify({ error: e.message.slice(0, 300) })); process.exit(1); });
JS
mkdir -p "$WORK/out"
docker run --rm --network host -v "$WORK:/w" -v "$WORK/out:/out" -w /w \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 > /dev/null 2>&1; node ui.js' < /dev/null > "$WORK/ui.out" 2>&1
UI=$(tail -1 "$WORK/ui.out")
check "window lists the blocking problem (Saytlar)" true "$(jq -r '.blocked // false' <<< "$UI" 2>/dev/null)"
if [[ "$(jq -r '.confirm // ""' <<< "$UI" 2>/dev/null)" == *"to'lash" ]]; then
  ok "upgrade to Premium offers \"... to'lash\""
else
  bad "upgrade button: $UI"
fi
if [ -n "${SHOTS:-}" ]; then cp "$WORK"/out/*.png "$SHOTS"/ 2>/dev/null || true; fi

echo "== downgrade once it fits"
for extra in "${EXTRAS[@]}"; do $MGR -m ispmgr webdomain.delete su="$U" elid="$extra" > /dev/null 2>&1; done
for _ in $(seq 30); do [ "$(sites_of "$U")" = 1 ] && break; sleep 2; done
req GET /api/v1/billing/wallet "${CH[@]}" > /dev/null
BEFORE=$(json '.balance | tonumber | floor')
code=$(req POST "/api/v1/billing/subscriptions/$SUB/change-plan" "${CH[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-start"}')
check "downgrade done at once" "200 downgrade null hosting-start" \
  "$code $(json .quote.direction) $(json .invoice) $(json .subscription.plan.code)"
CREDIT=$(json '-(.quote.amount | tonumber)')
req GET /api/v1/billing/wallet "${CH[@]}" > /dev/null
check "difference credited to the balance" "$((BEFORE + CREDIT))" "$(json '.balance | tonumber | floor')"
for _ in $(seq 60); do [ "$(preset_of "$U")" = start ] && break; sleep 2; done
check "panel preset" start "$(preset_of "$U")"
check "disk quota 10 GB" 10240 "$(user_limit "$U" limit_quota)"
check "CPU 75%" 75 "$(user_limit "$U" limit_cl_cpu)"
check "RAM 768 MB" 768 "$(user_limit "$U" limit_cl_pmem)"

echo "== staff terminates the account -> billing ends the subscription"
# The same lifecycle call DELETE /api/v1/hosting/accounts/{id} makes for staff.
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
req GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
check "account terminated" terminated \
  "$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .status' "$WORK/body")"
SUBSTATE=""
for _ in $(seq 30); do
  req GET "/api/v1/billing/subscriptions/$SUB" "${CH[@]}" > /dev/null
  SUBSTATE="$(json .status) $(json .auto_renew) $(json .open_invoice)"
  [ "${SUBSTATE%% *}" = cancelled ] && break
  sleep 2
done
check "subscription ended, no renewal, nothing to pay" "cancelled false null" "$SUBSTATE"
check "no open invoices" 0 \
  "$(sql billing_db "select count(*) from billing_invoice where user_id='$USER_ID' and status in ('open','overdue')")"
check "panel user removed" no "$(id "$U" > /dev/null 2>&1 && echo yes || echo no)"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
