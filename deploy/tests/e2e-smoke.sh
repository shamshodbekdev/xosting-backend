#!/usr/bin/env bash
# End-to-end smoke test of the production deployment, through the public HTTPS
# endpoints exactly as the browser apps call them (Origin headers, HttpOnly
# refresh cookies, multipart receipt upload):
#
#   register -> login -> dashboard session restore -> deposit with receipt
#   -> customer cannot approve -> admin approves -> balance credited -> logout
#
#   ADMIN_EMAIL=admin@xosting.net ADMIN_PASSWORD=... deploy/tests/e2e-smoke.sh
#
# Creates one customer e2e-<timestamp>@example.com and one deposit; prints the
# customer's user id on the last line (E2E_USER_ID=...) for clean-up.
set -Euo pipefail

API="${API:-https://api.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
ADMIN_ORIGIN="${ADMIN_ORIGIN:-https://admin.xosting.net}"
: "${ADMIN_EMAIL:?set ADMIN_EMAIL}" "${ADMIN_PASSWORD:?set ADMIN_PASSWORD}"

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
check() { local name="$1" want="$2" got="$3"; [ "$got" = "$want" ] && ok "$name ($got)" || bad "$name: want $want, got $got"; }

# req <origin> <jar> <method> <path> [curl args...] -> body in $WORK/body, status echoed
req() {
  local origin="$1" jar="$2" method="$3" path="$4"; shift 4
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$API$path" \
    -H "Origin: $origin" -b "$jar" -c "$jar" "$@"
}
json() { jq -r "$1" "$WORK/body"; }

echo "== front-ends"
for url in https://xosting.net/ "$AUTH_ORIGIN/" "$AUTH_ORIGIN/register" "$MY_ORIGIN/" "$ADMIN_ORIGIN/"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' -L --max-redirs 3 "$url")
  check "GET $url" 200 "$code"
done
check "http -> https redirect" 301 "$(curl -sS -o /dev/null -w '%{http_code}' http://xosting.net/)"

echo "== CORS"
acao=$(curl -sS -o /dev/null -D - -X OPTIONS "$API/api/v1/auth/token" -H "Origin: $AUTH_ORIGIN" \
  -H 'Access-Control-Request-Method: POST' -H 'Access-Control-Request-Headers: content-type' |
  tr -d '\r' | awk -F': ' 'tolower($1)=="access-control-allow-origin"{print $2}')
check "preflight from auth origin allowed" "$AUTH_ORIGIN" "$acao"
acao=$(curl -sS -o /dev/null -D - -X OPTIONS "$API/api/v1/auth/token" -H 'Origin: https://evil.example' \
  -H 'Access-Control-Request-Method: POST' | tr -d '\r' |
  awk -F': ' 'tolower($1)=="access-control-allow-origin"{print $2}')
check "preflight from foreign origin refused" "" "$acao"

echo "== register (auth.xosting.net)"
EMAIL="e2e-$(date +%s)@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"
CJAR="$WORK/customer.jar"; AJAR="$WORK/admin.jar"; : > "$CJAR"; : > "$AJAR"
code=$(req "$AUTH_ORIGIN" "$CJAR" POST /api/v1/auth/register -D "$WORK/hdr" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Test\",\"client\":\"customer\"}")
check "register" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
grep -qi '^set-cookie:.*secure.*httponly\|^set-cookie:.*httponly.*secure' "$WORK/hdr" \
  && ok "refresh cookie is Secure + HttpOnly" || bad "refresh cookie flags: $(grep -i '^set-cookie' "$WORK/hdr" | cut -c1-120)"

echo "== login"
: > "$CJAR"
code=$(req "$AUTH_ORIGIN" "$CJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "login" 200 "$code"
code=$(req "$AUTH_ORIGIN" "$WORK/none.jar" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"wrong-password\",\"client\":\"customer\"}")
check "login with wrong password rejected" 401 "$code"

echo "== dashboard (my.xosting.net restores the session from the cookie)"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/auth/token/refresh -H 'Content-Type: application/json' -d '{"client":"customer"}')
check "session restore via refresh cookie" 200 "$code"
TOKEN=$(json .access)
for path in /api/v1/auth/me /api/v1/billing/wallet /api/v1/billing/deposits/options /api/v1/billing/invoices \
            /api/v1/billing/subscriptions /api/v1/hosting/accounts /api/v1/domains "/api/v1/billing/plans?service_type=hosting"; do
  check "GET $path" 200 "$(req "$MY_ORIGIN" "$CJAR" GET "$path" -H "Authorization: Bearer $TOKEN")"
done
req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/wallet -H "Authorization: Bearer $TOKEN" > /dev/null
BAL_BEFORE=$(json '.balance')
check "unauthenticated wallet request" 401 "$(req "$MY_ORIGIN" "$WORK/none.jar" GET /api/v1/billing/wallet)"

echo "== deposit with receipt"
printf '\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x35\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82' > "$WORK/receipt.png"
AMOUNT=50000
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits -H "Authorization: Bearer $TOKEN" \
  -F "amount=$AMOUNT" -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png" -F comment=e2e-smoke)
check "create deposit" 201 "$code"
DEPOSIT_ID=$(json '.id // .deposit.id')
check "deposit is pending" pending "$(json '.status // .deposit.status')"
code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/billing/deposits/$DEPOSIT_ID/approve" -H "Authorization: Bearer $TOKEN")
check "customer cannot approve own deposit" 403 "$code"

echo "== admin approval (admin.xosting.net)"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$ADMIN_EMAIL\",\"password\":\"$ADMIN_PASSWORD\",\"client\":\"admin\"}")
check "admin login" 200 "$code"
ATOKEN=$(json .access)
code=$(req "$ADMIN_ORIGIN" "$WORK/c2.jar" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"admin\"}")
check "customer cannot sign in to admin" 403 "$code"
req "$ADMIN_ORIGIN" "$AJAR" GET "/api/v1/billing/deposits?status=pending&scope=all" -H "Authorization: Bearer $ATOKEN" > /dev/null
jq -e --arg id "$DEPOSIT_ID" '(.results // .) | map(.id) | index($id) != null' "$WORK/body" > /dev/null \
  && ok "admin sees the pending deposit" || bad "deposit $DEPOSIT_ID not in admin list"
code=$(curl -sS -o "$WORK/receipt.out" -w '%{http_code}' "$API/api/v1/billing/deposits/$DEPOSIT_ID/receipt" \
  -H "Origin: $ADMIN_ORIGIN" -H "Authorization: Bearer $ATOKEN")
check "admin downloads receipt" 200 "$code"
cmp -s "$WORK/receipt.png" "$WORK/receipt.out" && ok "receipt bytes intact" || bad "receipt differs"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEPOSIT_ID/approve" -H "Authorization: Bearer $ATOKEN")
check "admin approves deposit" 200 "$code"
check "deposit is approved" approved "$(json .status)"

echo "== balance credited"
req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/wallet -H "Authorization: Bearer $TOKEN" > /dev/null
BAL_AFTER=$(json '.balance')
check "wallet balance" "$(python3 -c "print(f'{float(\"$BAL_BEFORE\") + $AMOUNT:.2f}')")" \
  "$(python3 -c "print(f'{float(\"$BAL_AFTER\"):.2f}')")"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEPOSIT_ID/approve" -H "Authorization: Bearer $ATOKEN")
[ "$code" != 200 ] && ok "second approval refused ($code)" || bad "deposit approved twice"

echo "== logout"
check "logout" 205 "$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/auth/logout -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"client":"customer"}')"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/auth/token/refresh -H 'Content-Type: application/json' -d '{"client":"customer"}')
check "refresh after logout rejected" 401 "$code"
req "$ADMIN_ORIGIN" "$AJAR" POST /api/v1/auth/logout -H "Authorization: Bearer $ATOKEN" \
  -H 'Content-Type: application/json' -d '{"client":"admin"}' > /dev/null

echo
echo "RESULT: $PASS passed, $FAIL failed"
echo "E2E_USER_ID=$USER_ID E2E_DEPOSIT_ID=$DEPOSIT_ID"
[ "$FAIL" -eq 0 ]
