#!/usr/bin/env bash
# End-to-end test of the deposit methods customers can use (CHECKOUT.UZ and HUMO card
# transfers), through the public HTTPS API and a real browser:
#
#   offer:     the API offers exactly checkout + humo; every other method is refused
#   checkout:  a top-up opens a CHECKOUT.UZ payment (or, when the shop key is wrong,
#              fails cleanly: 502, deposit closed, nothing credited)
#   humo:      unique amount + full card number -> a bot notification (recorded the way
#              the listener records it) credits the wallet once
#              wrong amount -> unmatched -> staff attach it -> the amount received is credited
#              expired deposit -> staff approve it once
#   listener:  the billing-humo-listener container is connected to @HUMOcardbot
#   browser:   my.xosting.net shows only Checkout.uz and HUMO, a HUMO transfer goes from
#              instructions to "confirmed"; admin.xosting.net shows the HUMO bot tab
#
# No real money moves: bot notifications are simulated with message ids below zero
# (real Telegram ids are positive). Root on the host. Creates one customer and one
# temporary staff user (e2e-*@example.com) and deletes them and everything they made at
# the end (KEEP=1 keeps them).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
ADMIN_ORIGIN="${ADMIN_ORIGIN:-https://admin.xosting.net}"
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
DC=(deploy/xostingctl compose)

WORK="$(mktemp -d)"; chmod 755 "$WORK"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
check() { local name="$1" want="$2" got="$3"; [ "$got" = "$want" ] && ok "$name ($got)" || bad "$name: want $want, got $got"; }
req() {  # req <origin> <jar> <method> <path> [curl args...] -> body in $WORK/body, status echoed
  local origin="$1" jar="$2" method="$3" path="$4"; shift 4
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$API$path" \
    -H "Origin: $origin" -b "$jar" -c "$jar" "$@"
}
json() { jq -r "$1" "$WORK/body"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2"; }
# bot_credit <amount> <card last4> <message id>: what the listener does for a bot notice
bot_credit() {
  "${DC[@]}" exec -T -e "A=$1" -e "C=$2" -e "M=$3" billing-service python manage.py shell -c '
import os
from decimal import Decimal
from django.utils import timezone
from apps.billing import wallet
t = wallet.record_card_transfer(source="humo", message_id=int(os.environ["M"]), amount=Decimal(os.environ["A"]),
    currency="UZS", card_last4=os.environ["C"], received_at=timezone.now(), raw_text="e2e simulated notification")
print(t.status)' 2>/dev/null | tail -1
}

TS=$(date +%s)
EMAIL="e2e-pay-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"
STAFF_EMAIL="e2e-paystaff-$TS@example.com"; STAFF_PASSWORD="E2e-$(openssl rand -hex 12)"
CJAR="$WORK/customer.jar"; AJAR="$WORK/staff.jar"; : > "$CJAR"; : > "$AJAR"
USER_ID=""; STAFF_ID=""
MSG=$(( -TS * 10 ))   # simulated bot message ids: negative, unique per run

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: customer $EMAIL ($USER_ID), staff $STAFF_EMAIL ($STAFF_ID) left in place"
  else
    echo "== clean-up"
    if [ -n "$USER_ID" ]; then
      sql billing_db "begin;
        delete from billing_wallettransaction where user_id='$USER_ID';
        delete from billing_cardtransfer where message_id <= $MSG and message_id > $MSG - 10;
        delete from billing_cardtransfer where deposit_id in (select id from billing_deposit where user_id='$USER_ID');
        delete from payments_transaction where invoice_id in (select id from billing_invoice where user_id='$USER_ID');
        delete from billing_payment where user_id='$USER_ID';
        delete from billing_invoiceline where invoice_id in (select id from billing_invoice where user_id='$USER_ID');
        delete from billing_deposit where user_id='$USER_ID';
        delete from billing_invoice where user_id='$USER_ID';
        delete from billing_wallet where user_id='$USER_ID';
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
    left=0
    [ -n "$USER_ID" ] && left=$(sql billing_db "select (select count(*) from billing_deposit where user_id='$USER_ID')
        + (select count(*) from billing_invoice where user_id='$USER_ID')
        + (select count(*) from billing_wallet where user_id='$USER_ID')
        + (select count(*) from billing_cardtransfer where message_id <= $MSG and message_id > $MSG - 10)")
    left=$((left + $(sql auth_db "select count(*) from accounts_user where email in ('$EMAIL', '$STAFF_EMAIL')")))
    [ "$left" = 0 ] && echo "  test records deleted (customer, staff, deposits, invoices, transfers, wallet)" \
      || echo "  WARNING: $left test record(s) left"
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== accounts"
code=$(req "$AUTH_ORIGIN" "$CJAR" POST /api/v1/auth/register -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Payments\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null  # my.xosting.net needs a confirmed e-mail
STAFF_ID=$("${DC[@]}" exec -T -e "E=$STAFF_EMAIL" -e "P=$STAFF_PASSWORD" auth-service python manage.py shell -c '
import os
from django.contrib.auth import get_user_model
u = get_user_model().objects.create_user(email=os.environ["E"], password=os.environ["P"],
    first_name="E2E", last_name="Staff", role="staff")
print(u.id)' 2>/dev/null | tail -1)
[ -n "$STAFF_ID" ] && ok "temporary staff user" || bad "could not create staff user"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "customer signs in" 200 "$code"
TOKEN=$(json .access); CH=(-H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json')
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$STAFF_EMAIL\",\"password\":\"$STAFF_PASSWORD\",\"client\":\"admin\"}")
check "staff signs in" 200 "$code"
ATOKEN=$(json .access); AH=(-H "Authorization: Bearer $ATOKEN" -H 'Content-Type: application/json')
balance() { req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/wallet "${CH[@]}" > /dev/null; json .balance; }

echo "== offered methods"
code=$(req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/deposits/options "${CH[@]}")
check "options" "200 checkout,humo" "$code $(json '[.methods[].method] | join(",")')"
check "checkout limit" "1000.00-10000000.00" "$(json '.methods[] | select(.method=="checkout") | "\(.min_amount)-\(.max_amount)"')"
AUTO=$(json '.methods[] | select(.method=="humo") | .auto_confirm')
CARD=$(json '.humo_card.number // empty')
[ "$AUTO" = true ] && ok "HUMO mode: confirmed automatically by @HUMOcardbot" \
  || ok "HUMO mode: receipt + staff approval (HUMO Auto Pay off), card *${CARD: -4}"
# a small, valid PNG for receipts
python3 -c 'import struct,zlib,sys
c=lambda t,d: struct.pack(">I",len(d))+t+d+struct.pack(">I",zlib.crc32(t+d))
sys.stdout.buffer.write(b"\x89PNG\r\n\x1a\n"+c(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+c(b"IDAT",zlib.compress(b"\x00\xff\xff\xff"))+c(b"IEND",b""))' > "$WORK/receipt.png"
for m in payme click uzum paynet uzcard visa ton; do
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d "{\"amount\":10000,\"method\":\"$m\"}")
  check "$m refused" 400 "$code"
done
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d '{"amount":10000001,"method":"checkout"}')
check "checkout above 10 000 000 refused" 400 "$code"

echo "== CHECKOUT.UZ"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d '{"amount":1000,"method":"checkout"}')
if [ "$code" = 201 ]; then
  url=$(json .checkout.payment_url)
  [[ "$url" == https://checkout.uz/* ]] && ok "payment opened: $url" || bad "unexpected payment url: $url"
  check "deposit waits for the webhook" pending "$(json .deposit.status)"
  CHECKOUT_STATE="ok"
else
  CHECKOUT_STATE="error $code: $(json '.error.message // .detail // empty')"
  check "a failed checkout is a clean 502" 502 "$code"
  check "failed top-up closed, nothing credited" "rejected 0.00" \
    "$(sql billing_db "select status from billing_deposit where user_id='$USER_ID' and method='checkout' order by created_at desc limit 1") $(balance)"
  why=$(docker logs --since 2m "$("${DC[@]}" ps -q billing-service)" 2>&1 | grep 'top-up checkout failed' | tail -1 \
    | sed -n 's/.*"message": "top-up checkout failed: \([^"]*\)".*/\1/p')
  CHECKOUT_STATE="error $code: ${why:-see billing-service logs}"
  echo "  NOTE: CHECKOUT.UZ refused the payment: ${why:-see billing-service logs}"
fi

if [ "$AUTO" = true ]; then
echo "== HUMO: exact transfer"
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d '{"amount":5000,"method":"humo"}')
  check "humo deposit" 201 "$code"
  DEP1=$(json .deposit.id); AMT1=$(json .transfer.amount); CARD=$(json .transfer.card_number)
  check "full 16-digit card number" 16 "${#CARD}"
  awk -v a="$AMT1" 'BEGIN { exit !(a > 5000 && a < 6000) }' && ok "unique amount $AMT1" || bad "amount $AMT1"
  check "bot notice credits it" matched "$(bot_credit "$AMT1" "${CARD: -4}" "$MSG")"
  check "replayed notice is harmless" matched "$(bot_credit "$AMT1" "${CARD: -4}" "$MSG")"
  check "balance" "$AMT1" "$(balance)"
  
  echo "== HUMO: wrong amount, staff attach it"
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d '{"amount":7000,"method":"humo"}')
  DEP2=$(json .deposit.id)
  check "a transfer without the unique part stays unmatched" unmatched "$(bot_credit 7000 "${CARD: -4}" $((MSG - 1)))"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" GET "/api/v1/billing/card-transfers?status=unmatched" "${AH[@]}")
  TR=$(jq -r --arg a "7000.00" '[.results // . | .[] | select(.amount == $a and .raw_text == "e2e simulated notification")][0].id' "$WORK/body")
  [ -n "$TR" ] && [ "$TR" != null ] && ok "staff see it in HUMO bot transfers" || bad "unmatched transfer not listed"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/card-transfers/$TR/assign" "${AH[@]}" -d "{\"deposit\":\"$DEP2\"}")
  check "staff attach it" "200 matched" "$code $(json .status)"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/card-transfers/$TR/assign" "${AH[@]}" -d "{\"deposit\":\"$DEP2\"}")
  check "attaching twice is refused" 409 "$code"
  check "balance has the 7000 received" "$(awk -v a="$AMT1" 'BEGIN { printf "%.2f", a + 7000 }')" "$(balance)"
  
  echo "== HUMO: expired deposit, staff approve"
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" -d '{"amount":3000,"method":"humo"}')
  DEP3=$(json .deposit.id); AMT3=$(json .transfer.amount)
  sql billing_db "update billing_deposit set created_at = created_at - interval '2 hours', expires_at = now() - interval '61 minutes' where id='$DEP3'" > /dev/null
  "${DC[@]}" exec -T billing-service python manage.py shell -c 'from apps.billing import wallet; wallet.expire_card_transfer_deposits()' > /dev/null 2>&1
  code=$(req "$ADMIN_ORIGIN" "$AJAR" GET "/api/v1/billing/deposits/$DEP3" "${AH[@]}")
  check "expired, still approvable" "rejected true false" "$(json '"\(.status) \(.can_approve) \(.can_reject)"')"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP3/approve" "${AH[@]}")
  check "staff approve it" "200 approved" "$code $(json .status)"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP3/approve" "${AH[@]}")
  check "approving twice is refused" 409 "$code"
  check "customers cannot use the staff endpoints" 403 "$(req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/card-transfers "${CH[@]}")"
  EXPECT=$(awk -v a="$AMT1" -v c="$AMT3" 'BEGIN { printf "%.2f", a + 7000 + c }')
  check "balance" "$EXPECT" "$(balance)"
  
else
echo "== HUMO with a receipt, staff approve"
check "options give the full card to pay to" 16 "${#CARD}"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits -H "Authorization: Bearer $TOKEN" -F amount=5000 -F method=humo)
check "a receipt is required" 400 "$code"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits -H "Authorization: Bearer $TOKEN" \
  -F amount=5000 -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png")
check "deposit with receipt" "201 manual pending" "$code $(json '"\(.deposit.channel) \(.deposit.status)"')"
DEP1=$(json .deposit.id)
code=$(req "$ADMIN_ORIGIN" "$AJAR" GET "/api/v1/billing/deposits?channel=manual,auto&status=pending&scope=all" "${AH[@]}")
check "staff see it waiting" 1 "$(jq --arg id "$DEP1" '[.results // . | .[] | select(.id == $id and .can_approve and .can_reject)] | length' "$WORK/body")"
check "staff open the receipt" 200 "$(req "$ADMIN_ORIGIN" "$AJAR" GET "/api/v1/billing/deposits/$DEP1/receipt" "${AH[@]}")"
check "customers cannot approve" 403 "$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/billing/deposits/$DEP1/approve" "${CH[@]}")"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP1/approve" "${AH[@]}")
check "staff approve" "200 approved" "$code $(json .status)"
check "approving twice is refused" 409 "$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP1/approve" "${AH[@]}")"
check "balance" 5000.00 "$(balance)"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits -H "Authorization: Bearer $TOKEN" \
  -F amount=8000 -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png")
DEP2=$(json .deposit.id)
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP2/reject" "${AH[@]}" -d '{"reason":"e2e: chek mos emas"}')
check "staff reject" "200 rejected" "$code $(json .status)"
check "a rejected deposit cannot be approved" 409 "$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEP2/approve" "${AH[@]}")"
check "balance unchanged" 5000.00 "$(balance)"
check "customers cannot use the staff endpoints" 403 "$(req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/card-transfers "${CH[@]}")"

fi
echo "== HUMO listener"
state=$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' xosting-billing-humo-listener-1 2>/dev/null || echo missing)
[[ "$state" == running* ]] && ok "billing-humo-listener running (restarts: ${state#* })" || bad "listener: $state"
docker logs --tail 200 xosting-billing-humo-listener-1 2>&1 | grep -q 'Connected; listening to @HUMOcardbot' \
  && ok "connected to @HUMOcardbot" || bad "listener has not connected to @HUMOcardbot"

echo "== browser (my.xosting.net, admin.xosting.net)"
cat > "$WORK/ui.mjs" <<'JS'
import { chromium } from "playwright";
const { EMAIL, PASSWORD, STAFF_EMAIL, STAFF_PASSWORD, MY, ADMIN, AUTH, OUT } = process.env;
const result = {};
const browser = await chromium.launch();
// Sign in through whichever login form the app shows (auth.xosting.net or its own page).
async function signIn(page, origin, email, password, landing) {
  await page.goto(`${origin}${landing}`, { waitUntil: "networkidle" });
  const form = page.locator("#email");
  if (await form.count()) {
    await page.fill("#email", email);
    await page.fill("#password", password);
    await page.click("button[type=submit]");
    await form.waitFor({ state: "detached", timeout: 30000 });
    await page.waitForLoadState("networkidle");
  }
  await page.goto(`${origin}${landing}`, { waitUntil: "networkidle" });
}
try {
  const page = await (await browser.newContext({ viewport: { width: 1280, height: 1000 } })).newPage();
  await signIn(page, MY, EMAIL, PASSWORD, "/uz/dashboard/deposit");
  await page.getByRole("tab").first().waitFor({ timeout: 20000 });
  result.tabs = await page.getByRole("tab").allInnerTexts();
  const autoPanel = page.locator("#deposit-panel-auto");
  result.autoMethods = await autoPanel.locator("input[name=auto-method]").evaluateAll((els) => els.map((e) => e.value));
  result.autoText = await autoPanel.innerText();
  await page.screenshot({ path: `${OUT}/deposit-auto.png`, fullPage: true });
  await page.getByRole("tab", { name: /Kartaga/ }).click();
  const manual = page.locator("#deposit-panel-manual");
  result.manualMethods = await manual.locator("input[name=manual-method]").evaluateAll((els) => els.map((e) => e.value));
  result.manualText = await manual.innerText();
  await manual.locator("#manual-amount").fill("4000");
  if (process.env.AUTO === "true") {
    await manual.getByRole("button", { name: /Davom etish/ }).click();
    await manual.getByText("Aynan shu summani o'tkazing").waitFor({ timeout: 15000 });
    result.transferText = await manual.innerText();
    result.cardClipped = await manual.locator("[data-card-number]").evaluate((e) => e.scrollWidth > e.clientWidth);
    await page.screenshot({ path: `${OUT}/deposit-humo.png`, fullPage: true });
    console.log("READY_FOR_CREDIT");
    await manual.getByText("To'lov qabul qilindi", { exact: false }).first().waitFor({ timeout: 60000 });
    result.confirmed = true;
    await page.screenshot({ path: `${OUT}/deposit-confirmed.png`, fullPage: true });
  } else {
    result.transferText = result.manualText;
    result.cardClipped = await manual.locator("[data-card-number]").evaluate((e) => e.scrollWidth > e.clientWidth);
    await manual.locator("input[type=file]").setInputFiles("/w/receipt.png");
    await page.screenshot({ path: `${OUT}/deposit-humo.png`, fullPage: true });
    await manual.getByRole("button", { name: /Yuborish/ }).click();
    await manual.getByText("To'lovingiz admin tasdiqlashini kutmoqda").first().waitFor({ timeout: 20000 });
    result.submitted = true;
    await page.screenshot({ path: `${OUT}/deposit-submitted.png`, fullPage: true });
  }

  // Phone screen: the card number must be readable in full there too
  const phone = await (await browser.newContext({ viewport: { width: 375, height: 800 }, storageState: await page.context().storageState() })).newPage();
  await phone.goto(`${MY}/uz/dashboard/deposit`, { waitUntil: "networkidle" });
  await phone.getByRole("tab", { name: /Kartaga/ }).click({ timeout: 20000 });
  const phoneCard = phone.locator("#deposit-panel-manual [data-card-number]");
  if (await phoneCard.count()) {
    result.phoneCardClipped = await phoneCard.first().evaluate((e) => e.scrollWidth > e.clientWidth);
    // each line of the number must hold whole 4-digit groups
    result.phoneCardGroupsWhole = await phoneCard.first().evaluate((e) => {
      const range = document.createRange();
      const node = e.firstChild;
      const tops = [];
      for (let i = 0; i < node.textContent.length; i++) {
        range.setStart(node, i); range.setEnd(node, i + 1);
        tops.push(Math.round(range.getBoundingClientRect().top));
      }
      return node.textContent.split("").every((ch, i) => ch === " " || i === 0 || node.textContent[i - 1] === " " || tops[i] === tops[i - 1]);
    });
  }
  await phone.screenshot({ path: `${OUT}/deposit-phone.png`, fullPage: true });

  const admin = await (await browser.newContext({ viewport: { width: 1280, height: 1000 } })).newPage();
  await signIn(admin, ADMIN, STAFF_EMAIL, STAFF_PASSWORD, "/dashboard/payments");
  if (process.env.AUTO !== "true") {
    const row = admin.getByRole("button", { name: /Chekni ko'rish/ }).first();
    await row.waitFor({ timeout: 20000 });
    await row.click();
    const dialog = admin.getByRole("dialog");
    await dialog.getByRole("img", { name: /to'lov cheki/i }).waitFor({ timeout: 15000 });
    await admin.screenshot({ path: `${OUT}/admin-receipt.png`, fullPage: true });
    await dialog.getByRole("button", { name: /^Tasdiqlash$/ }).click();
    await admin.getByText("To'lov tasdiqlandi").first().waitFor({ timeout: 15000 });
    result.adminApproved = true;
  }
  await admin.getByRole("tab", { name: /HUMO bot/ }).click({ timeout: 20000 });
  await admin.waitForTimeout(1500);
  result.adminTabs = await admin.getByRole("tab").allInnerTexts();
  result.adminText = await admin.locator("main").innerText();
  await admin.screenshot({ path: `${OUT}/admin-humo-bot.png`, fullPage: true });
} catch (error) {
  result.error = String(error).slice(0, 400);
} finally {
  await browser.close();
  console.log("RESULT " + JSON.stringify(result));
}
JS
mkdir -p "$WORK/shots"; chmod 777 "$WORK/shots"
docker run --rm --network host -v "$WORK:/w" -w /w --ipc=host \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e STAFF_EMAIL="$STAFF_EMAIL" -e STAFF_PASSWORD="$STAFF_PASSWORD" \
  -e MY="$MY_ORIGIN" -e ADMIN="$ADMIN_ORIGIN" -e AUTH="$AUTH_ORIGIN" -e OUT=/w/shots -e AUTO="$AUTO" \
  "$PLAYWRIGHT_IMAGE" sh -c 'cd /w && npm init -y >/dev/null 2>&1 && npm i --silent playwright@1.58.0 >/dev/null 2>&1 && node ui.mjs' \
  > "$WORK/ui.log" 2>&1 &
UI_PID=$!
for _ in $(seq 1 180); do grep -q READY_FOR_CREDIT "$WORK/ui.log" 2>/dev/null && break; kill -0 $UI_PID 2>/dev/null || break; sleep 1; done
if grep -q READY_FOR_CREDIT "$WORK/ui.log"; then
  DEP4=$(sql billing_db "select amount from billing_deposit where user_id='$USER_ID' and status='pending' and channel='auto' order by created_at desc limit 1")
  check "browser HUMO transfer: bot notice" matched "$(bot_credit "$DEP4" "${CARD: -4}" $((MSG - 2)))"
fi
wait $UI_PID
R=$(sed -n 's/^RESULT //p' "$WORK/ui.log")
[ -n "$R" ] || { bad "browser run failed"; tail -20 "$WORK/ui.log"; R='{}'; }
[ "$(jq -r '.error // empty' <<<"$R")" = "" ] || bad "browser: $(jq -r .error <<<"$R")"
check "dashboard tabs" "2" "$(jq -r '.tabs | length' <<<"$R")"
check "online methods on the page" checkout "$(jq -r '.autoMethods | join(",")' <<<"$R")"
check "transfer methods on the page" humo "$(jq -r '.manualMethods | join(",")' <<<"$R")"
jq -r '.autoText' <<<"$R" | grep -q 'Payme, Click, Humo, Uzcard va boshqa bank ilovalari' && ok "Checkout.uz lists the banking apps" || bad "Checkout.uz sub-methods missing"
hidden=$(jq -r '[.autoText, .manualText] | join(" ")' <<<"$R" | grep -oiE 'Toncoin|Uzum|Paynet|Visa|8600 \*|4278 \*|9860 \*\*\*\* \*\*\*\* 1234' | sort -u | paste -sd, || true)
check "no other method or placeholder card on the page" "" "$hidden"
jq -r '.transferText' <<<"$R" | tr -d ' ' | grep -q "$CARD" && ok "HUMO instructions show the full card number" || bad "card number not shown"
check "card number is not cut off (desktop)" false "$(jq -r '.cardClipped' <<<"$R")"
if [ "$AUTO" != true ]; then
  check "card number is not cut off (phone, 375px)" false "$(jq -r '.phoneCardClipped' <<<"$R")"
  check "card number wraps only between groups (phone)" true "$(jq -r '.phoneCardGroupsWhole' <<<"$R")"
fi
if [ "$AUTO" = true ]; then
  check "page turns to confirmed after the bot notice" true "$(jq -r '.confirmed // false' <<<"$R")"
else
  check "customer sends a receipt from the page" true "$(jq -r '.submitted // false' <<<"$R")"
  check "staff approve it in admin.xosting.net (receipt shown)" true "$(jq -r '.adminApproved // false' <<<"$R")"
  check "balance after the browser deposit" 9000.00 "$(balance)"
fi
jq -r '(.adminTabs // []) | join("|")' <<<"$R" | grep -q 'HUMO bot' && ok "admin: HUMO bot tab" || bad "admin HUMO bot tab missing"
jq -r '.adminText // ""' <<<"$R" | grep -q "Mos kelmadi\|Biriktirilgan\|Mos kelmagan o'tkazma yo'q" && ok "admin: bot transfers list" || bad "admin: no transfer list"
if [ -n "${SHOTS:-}" ]; then mkdir -p "$SHOTS" && cp "$WORK"/shots/*.png "$SHOTS"/ 2>/dev/null && echo "  screenshots: $SHOTS"; fi

echo
echo "CHECKOUT.UZ: ${CHECKOUT_STATE}"
printf 'passed %d, failed %d\n' "$PASS" "$FAIL"
[ "$FAIL" = 0 ]
