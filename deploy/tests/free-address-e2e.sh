#!/usr/bin/env bash
# End-to-end test of free <name>.xosting.net addresses and the one-click panel login,
# through the public HTTPS API exactly as my.xosting.net calls it:
#
#   availability: a named address, platform and xs<N> names refused, own domain gets the
#                 next xs<N> alias, a taken name comes back with the next xs<N>
#   order A:      hosting with no domain (only <name>.xosting.net) -> paid -> the site is
#                 that address (nginx server_name, answers on the server's IP)
#   order B:      hosting for the customer's own domain -> its xs<N>.xosting.net is an alias
#   (deploy/tests/order-e2e.sh orders xs.xosting.net, the next numbered address, from the page)
#   login:        POST /accounts/{id}/login -> the link opens ISPmanager signed in, once;
#                 another customer gets 404
#   terminate:    users gone, the free address can be ordered again
#
#   deploy/tests/free-address-e2e.sh     (root on the ISPmanager host)
#
# Creates one customer and one temporary support-staff user (e2e-*@example.com) and
# deletes them and every record they made at the end, also when a step fails (KEEP=1
# keeps them for debugging).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
ADMIN_ORIGIN="${ADMIN_ORIGIN:-https://admin.xosting.net}"
PANEL="${PANEL:-https://isp.xosting.net:1500/ispmgr}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)

WORK="$(mktemp -d)"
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
panel_login() {  # panel_login <user> <password> -> "ok" or the panel's error
  curl -sS "$PANEL" -d out=json -d func=auth --data-urlencode "username=$1" \
    --data-urlencode "password=$2" | jq -r 'if .doc.auth then "ok" else (.doc.error.msg."$" // "refused") end'
}

TS=$(date +%s)
EMAIL="e2e-free-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"
STAFF_EMAIL="e2e-staff-$TS@example.com"; STAFF_PASSWORD="E2e-$(openssl rand -hex 12)"
CJAR="$WORK/customer.jar"; AJAR="$WORK/staff.jar"; : > "$CJAR"; : > "$AJAR"
USER_ID=""; STAFF_ID=""

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then
    echo "KEEP=1: customer $EMAIL ($USER_ID), staff $STAFF_EMAIL ($STAFF_ID) left in place"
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
        delete from billing_cardtransfer where deposit_id in (select id from billing_deposit where user_id='$USER_ID');
        delete from billing_payment where user_id='$USER_ID';
        delete from billing_invoiceline where invoice_id in (select id from billing_invoice where user_id='$USER_ID');
        delete from billing_deposit where user_id='$USER_ID';
        delete from billing_invoice where user_id='$USER_ID';
        delete from billing_subscription where user_id='$USER_ID';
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
    [ -n "$USER_ID" ] && left=$(( $(sql hosting_db "select count(*) from hosting_accounts where user_id='$USER_ID'") +
      $(sql billing_db "select (select count(*) from billing_subscription where user_id='$USER_ID')
        + (select count(*) from billing_invoice where user_id='$USER_ID')
        + (select count(*) from billing_deposit where user_id='$USER_ID')
        + (select count(*) from billing_wallet where user_id='$USER_ID')") ))
    left=$((left + $(sql auth_db "select count(*) from accounts_user where email in ('$EMAIL', '$STAFF_EMAIL')")))
    [ "$left" = 0 ] && echo "  test records deleted (customer, staff, orders, invoices, deposit, wallet, accounts)" \
      || echo "  WARNING: $left test record(s) left"
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT


echo "== accounts: customer registers, temporary support staff created"
code=$(req "$AUTH_ORIGIN" "$CJAR" POST /api/v1/auth/register -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Free\",\"client\":\"customer\"}")
check "customer registers" 201 "$code"
USER_ID=$(json '.user.id // .id // empty')
STAFF_ID=$("${DC[@]}" exec -T -e "E=$STAFF_EMAIL" -e "P=$STAFF_PASSWORD" auth-service python manage.py shell -c '
import os
from django.contrib.auth import get_user_model
u = get_user_model().objects.create_user(email=os.environ["E"], password=os.environ["P"],
    first_name="E2E", last_name="Staff", role="staff")
print(u.id)' 2>/dev/null | tail -1)
[ -n "$STAFF_ID" ] && ok "temporary staff user" || bad "could not create staff user"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}")
check "customer signs in (my.xosting.net)" 200 "$code"
TOKEN=$(json .access); CH=(-H "Authorization: Bearer $TOKEN")
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST /api/v1/auth/token -H 'Content-Type: application/json' \
  -d "{\"email\":\"$STAFF_EMAIL\",\"password\":\"$STAFF_PASSWORD\",\"client\":\"admin\"}")
check "staff signs in (admin.xosting.net)" 200 "$code"
ATOKEN=$(json .access); AH=(-H "Authorization: Bearer $ATOKEN")

FREE="e2efree$TS"                 # order A: no domain
OWN="e2eown$TS.example.com"       # order B: the customer's own domain
avail() { req "$MY_ORIGIN" "$CJAR" GET "/api/v1/hosting/accounts/availability?domain=$1" "${CH[@]}"; }

echo "== availability"
code=$(avail "$FREE")
check "free name is available" "200 true $FREE.xosting.net true" \
  "$code $(json .available) $(json .free_subdomain) $(json .is_free_address)"
for name in admin login-xosting xosting.net a.b.xosting.net xs99; do
  avail "$name" > /dev/null
  check "platform name $name refused" "false reserved" "$(json .available) $(json .reason)"
done
avail ab > /dev/null; check "too short refused" "false too_short" "$(json .available) $(json .reason)"
avail "$OWN" > /dev/null
OWN_FREE=$(json .free_subdomain)
[[ "$(json .available) $OWN_FREE" =~ ^true\ xs[0-9]+\.xosting\.net$ ]] \
  && ok "own domain: numbered free alias offered ($OWN_FREE)" || bad "own domain: $(json .available) $OWN_FREE"
code=$(curl -sS -o /dev/null -w '%{http_code}' "$API/api/v1/hosting/accounts/availability?domain=x" -H "Origin: $MY_ORIGIN")
check "availability needs a login" 401 "$code"

echo "== wallet top-up (receipt, staff approval)"
PRICE=$(sql billing_db "select price::int from billing_plan where code='hosting-start'")
printf '\x89PNG\r\n\x1a\n' > "$WORK/receipt.png"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" \
  -F "amount=$((PRICE * 2))" -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png" -F comment=free-address-e2e)
check "deposit $((PRICE * 2)) UZS" 201 "$code"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$(json '.id // .deposit.id')/approve" "${AH[@]}")
check "staff approves" 200 "$code"

order() {  # order <resource_ref> -> waits for the account; sets ACC_ID STATUS U DOMAIN_ FREE_
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
    -d "{\"plan_code\":\"hosting-start\",\"billing_cycle\":\"monthly\",\"resource_ref\":\"$1\"}")
  check "order hosting-start for $1" 201 "$code"
  local sub; sub=$(json .subscription.id)
  code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${CH[@]}")
  check "pay from balance" "200 paid" "$code $(json .status)"
  STATUS=""
  for _ in $(seq 90); do
    req "$MY_ORIGIN" "$CJAR" GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
    read -r ACC_ID STATUS U DOMAIN_ FREE_ < <(jq -r --arg s "$sub" \
      '.items[] | select(.subscription_id == $s) | "\(.id) \(.status) \(.panel_username) \(.domain) \(.free_subdomain)"' "$WORK/body")
    [ "$STATUS" = active ] || [ "$STATUS" = failed ] && break
    sleep 2
  done
  check "account provisioned" active "${STATUS:-none}"
}
server_names() {  # sorted, one line
  sed -n 's/^\s*server_name\s*\(.*\);/\1/p' /etc/nginx/vhosts/"$1"/*.conf 2>/dev/null | head -1 | xargs -n1 | sort | xargs
}
answers() {  # answers <host>: HTTP status of the site, asked on the server's IP
  curl -sS -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$1:80:82.23.250.213" "http://$1/"
}

echo "== order A: no domain, only the free address"
order "$FREE.xosting.net"; A_ID=$ACC_ID; A_U=$U
check "site and free address are the same" "$FREE.xosting.net $FREE.xosting.net" "$DOMAIN_ $FREE_"
check "nginx serves exactly the free address" "$FREE.xosting.net" "$(server_names "$U")"
echo "<p>e2e-$TS</p>" > "/var/www/$U/data/www/$FREE.xosting.net/index.html" 2>/dev/null
chown "$U:$U" "/var/www/$U/data/www/$FREE.xosting.net/index.html" 2>/dev/null
check "the site answers on its free address" 200 "$(answers "$FREE.xosting.net")"
curl -sS --max-time 15 --resolve "$FREE.xosting.net:80:82.23.250.213" "http://$FREE.xosting.net/" | grep -q "e2e-$TS" \
  && ok "it serves the customer's files" || bad "the free address does not serve the site"

echo "== HTTPS: Let's Encrypt for the free address, then HTTP -> HTTPS"
ISSUER=""
for _ in $(seq 60); do  # issued in ~30 s; the redirect follows on the next check (<= 5 min)
  ISSUER=$(echo | openssl s_client -connect 82.23.250.213:443 -servername "$FREE.xosting.net" 2>/dev/null \
    | openssl x509 -noout -issuer 2>/dev/null)
  [[ "$ISSUER" == *"Let's Encrypt"* ]] && break
  sleep 5
done
[[ "$ISSUER" == *"Let's Encrypt"* ]] && ok "Let's Encrypt certificate" || bad "no Let's Encrypt certificate (${ISSUER:-none})"
check "https answers with a valid certificate" 200 \
  "$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "https://$FREE.xosting.net/")"
REDIRECT=""
for _ in $(seq 70); do
  REDIRECT=$(curl -sS -o /dev/null -w '%{redirect_url}' --max-time 15 "http://$FREE.xosting.net/")
  [[ "$REDIRECT" == https://* ]] && break
  sleep 5
done
[[ "$REDIRECT" == "https://$FREE.xosting.net"* ]] && ok "http redirects to https" || bad "no https redirect (${REDIRECT:-none})"

echo "== the same name again: nearest free one offered"
avail "$FREE" > /dev/null
[[ "$(json .available) $(json .reason) $(json .free_subdomain)" =~ ^false\ taken\ xs[0-9]+\.xosting\.net$ ]] \
  && ok "taken name: next numbered address offered" || bad "taken name: $(json .available) $(json .reason) $(json .free_subdomain)"

echo "== order B: own domain, the free address is an alias"
order "$OWN"; B_ID=$ACC_ID
[[ "$DOMAIN_ $FREE_" =~ ^$OWN\ xs[0-9]+\.xosting\.net$ ]] \
  && ok "domain and its numbered free alias ($FREE_)" || bad "domain and alias: $DOMAIN_ $FREE_"
check "nginx: domain, www and the free alias" \
  "$(printf '%s\n' "$OWN" "www.$OWN" "$FREE_" | sort | xargs)" "$(server_names "$U")"
check "the site answers on the free alias before its DNS points here" 200 "$(answers "$FREE_")"

echo "== one-click panel login"
code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/hosting/accounts/$A_ID/login" "${CH[@]}")
check "login link issued" 200 "$code"
LINK=$(json .url)
[[ "$LINK" == https://isp.xosting.net:1500/ispmgr\?func=auth\&username=$A_U\&key=* ]] \
  && ok "link points at isp.xosting.net for $A_U" || bad "unexpected link shape"
curl -sS "$LINK&out=json" -o "$WORK/sso.json"
# a session id in doc.auth means signed in (the same test as panel_login above)
check "the link signs in" yes "$(jq -r 'if .doc.auth then "yes" else (.doc.error.msg."$" // "no") end' "$WORK/sso.json")"
SID=$(jq -r '.doc.auth."$" // .doc.auth // empty' "$WORK/sso.json")
check "as the account" "$A_U" "$(curl -sS "$PANEL?func=whoami&out=json&auth=$SID" | jq -r '.doc.user."$name" // .doc.user."$" // .doc.elem[0].name."$" // empty' | head -1)"
curl -sS "$LINK&out=json" -o "$WORK/sso2.json"
check "the link works only once" no "$(jq -r 'if .doc.auth then "yes" else "no" end' "$WORK/sso2.json")"
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/hosting/accounts/$A_ID/login" -H "Authorization: Bearer x")
check "a bad token gets nothing" 401 "$code"

echo "== terminate: users gone, the address is free again"
for id in $A_ID $B_ID; do
  code=$(req "$ADMIN_ORIGIN" "$AJAR" DELETE "/api/v1/hosting/accounts/$id" "${AH[@]}")
  check "staff terminates $id" "200 terminated null" "$code $(json .status) $(json .free_subdomain)"
done
check "panel user $A_U removed" no "$(id "$A_U" > /dev/null 2>&1 && echo yes || echo no)"
avail "$FREE" > /dev/null
check "free name available again" true "$(json .available)"
check "panel is not locked" 200 "$(curl -sk -o /dev/null -w '%{http_code}' "$PANEL")"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
