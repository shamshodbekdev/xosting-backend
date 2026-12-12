#!/usr/bin/env bash
# End-to-end test of every hosting plan, through the public HTTPS API exactly as the
# browser apps call it (Origin headers, cookies), plus checks on the panel host:
#
#   catalogue: the website and the API sell exactly the ten plans of plans.tsv (nano ... ultra),
#              express is neither listed nor orderable
#   per plan:  order on my.xosting.net -> pay from balance -> account provisioned by
#              hosting-service from the billing event -> ISPmanager preset, LVE limits,
#              disk + inode quotas match plans.tsv -> customer sets a panel password and
#              logs in -> disk quota stops a write past the limit -> inode quota stops
#              file creation past the limit -> staff suspend (panel login refused)
#              -> resume (login works) -> terminate (user, LVE and quotas gone)
#
#   deploy/tests/plans-e2e.sh            the plans with up to 20 GB of disk (the disk check
#                                        fills each account to its limit: the bigger plans need
#                                        that much free space, PLANS="smart expert max mega ultra")
#   PLANS="start" deploy/tests/plans-e2e.sh
#
# Root on the ISPmanager host. Creates one customer and one temporary support-staff user
# (both e2e-*@example.com) and deletes them and every record they made at the end, also
# when a step fails (KEEP=1 keeps them for debugging).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
ADMIN_ORIGIN="${ADMIN_ORIGIN:-https://admin.xosting.net}"
PANEL="${PANEL:-https://isp.xosting.net:1500/ispmgr}"
PLANS="${PLANS:-nano mini start plus standard}"
TSV=deploy/ispmanager/plans.tsv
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
tsv() {  # tsv <preset> <column name> -> value from plans.tsv
  awk -v p="$1" -v c="$2" '/^# preset/ {for (i = 2; i <= NF; i++) col[$i] = i - 1}
    !/^#/ && $1 == p {print $col[c]}' "$TSV"
}
panel_login() {  # panel_login <user> <password> -> "ok" or the panel's error
  curl -sS "$PANEL" -d out=json -d func=auth --data-urlencode "username=$1" \
    --data-urlencode "password=$2" | jq -r 'if .doc.auth then "ok" else (.doc.error.msg."$" // "refused") end'
}

TS=$(date +%s)
EMAIL="e2e-plans-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"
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

echo "== plans are the same everywhere (billing = plans.tsv = ISPmanager presets)"
deploy/ispmanager/check-plans.sh > "$WORK/plans.txt" && ok "check-plans.sh" || { bad "check-plans.sh"; cat "$WORK/plans.txt"; }

echo "== catalogue: exactly the 10 hosting plans, no express"
code=$(curl -sS -o "$WORK/body" -w '%{http_code}' "$API/api/v1/billing/plans?service_type=hosting" -H "Origin: $MY_ORIGIN")
check "public hosting plans" "200 hosting-nano,hosting-mini,hosting-start,hosting-plus,hosting-standard,hosting-smart,hosting-expert,hosting-max,hosting-mega,hosting-ultra" \
  "$code $(jq -r 'map(.code) | join(",")' "$WORK/body")"
curl -sS -o "$WORK/body" "$API/api/v1/billing/plans" -H "Origin: $MY_ORIGIN"
check "no plan of any type mentions express" 0 "$(jq '[.[] | select(.code + .name | test("express"; "i"))] | length' "$WORK/body")"
for lang in "" ru en uz-cyrl; do
  curl -sS "https://xosting.net/$lang" -o "$WORK/landing.html"
  names=$(grep -oE '>(Nano|Mini|Start|Plus|Standard|Smart|Expert|Max|Mega|Ultra|Business|Premium|Ultimate)<' "$WORK/landing.html" | sort -u | tr -d '<>' | paste -sd,)
  check "xosting.net/$lang pricing shows the 10 plans" "Expert,Max,Mega,Mini,Nano,Plus,Smart,Standard,Start,Ultra" "$names"
  check "xosting.net/$lang does not mention express" 0 "$(grep -oic 'express' "$WORK/landing.html")"
done
grep -q '2 GB NVMe SSD' "$WORK/landing.html" && grep -q '150 GB NVMe SSD' "$WORK/landing.html" \
  && ok "landing shows 2 GB / 150 GB (Nano / Ultra)" || bad "landing disk sizes"

echo "== accounts: customer registers, temporary support staff created"
code=$(req "$AUTH_ORIGIN" "$CJAR" POST /api/v1/auth/register -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"E2E\",\"last_name\":\"Plans\",\"client\":\"customer\"}")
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

echo "== express cannot be ordered"
for code_ in hosting-express express; do
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
    -d "{\"plan_code\":\"$code_\",\"billing_cycle\":\"monthly\",\"resource_ref\":\"express-$TS.example.com\"}")
  [[ "$code" =~ ^4 ]] && ok "order $code_ refused ($code $(json '.detail // .code // empty' | head -c 60))" \
    || bad "order $code_ accepted: $code"
done
check "no subscription was created" 0 "$(sql billing_db "select count(*) from billing_subscription where user_id='$USER_ID'")"

echo "== wallet top-up (receipt, staff approval)"
TOTAL=0
for p in $PLANS; do TOTAL=$((TOTAL + $(sql billing_db "select price::int from billing_plan where code='hosting-$p'"))); done
printf '\x89PNG\r\n\x1a\n' > "$WORK/receipt.png"
code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/deposits "${CH[@]}" \
  -F "amount=$TOTAL" -F method=humo -F "receipt=@$WORK/receipt.png;type=image/png" -F comment=plans-e2e)
check "deposit $TOTAL UZS" 201 "$code"
DEPOSIT_ID=$(json '.id // .deposit.id')
code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/billing/deposits/$DEPOSIT_ID/approve" "${AH[@]}")
check "staff approves" 200 "$code"

for p in $PLANS; do
  echo "== plan $p"
  DOMAIN="$p-$TS.example.com"
  PRICE=$(sql billing_db "select price::int from billing_plan where code='hosting-$p'")
  req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/wallet "${CH[@]}" > /dev/null; BAL0=$(json '.balance | tonumber | floor')

  # -- order + pay, the calls my.xosting.net makes (placeOrder)
  code=$(req "$MY_ORIGIN" "$CJAR" POST /api/v1/billing/subscriptions "${CH[@]}" -H 'Content-Type: application/json' \
    -d "{\"plan_code\":\"hosting-$p\",\"billing_cycle\":\"monthly\",\"resource_ref\":\"$DOMAIN\"}")
  check "order hosting-$p for $DOMAIN" 201 "$code"
  INVOICE_ID=$(json .invoice.id); SUB_ID=$(json .subscription.id)
  check "invoice total" "$PRICE" "$(json '.invoice.total | tonumber | floor')"
  code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/billing/invoices/$INVOICE_ID/pay-with-balance" "${CH[@]}")
  check "pay from balance" "200 paid" "$code $(json .status)"
  req "$MY_ORIGIN" "$CJAR" GET /api/v1/billing/wallet "${CH[@]}" > /dev/null
  check "balance charged" "$((BAL0 - PRICE))" "$(json '.balance | tonumber | floor')"

  # -- provisioning (hosting-service consumes subscription.activated)
  status=""; ACC_ID=""; U=""
  for _ in $(seq 90); do
    req "$MY_ORIGIN" "$CJAR" GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
    read -r ACC_ID status U < <(jq -r --arg d "$DOMAIN" '.items[] | select(.domain == $d) | "\(.id) \(.status) \(.panel_username)"' "$WORK/body")
    [ "$status" = active ] || [ "$status" = failed ] && break
    sleep 2
  done
  check "account provisioned and visible to the customer" active "${status:-none}"
  check "account belongs to the subscription" "$SUB_ID" \
    "$(jq -r --arg d "$DOMAIN" '.items[] | select(.domain == $d) | .subscription_id' "$WORK/body")"
  [ "$status" = active ] || continue
  uid=$(id -u "$U"); home=$(getent passwd "$U" | cut -d: -f6)

  # -- limits: ISPmanager user, LVE, quotas
  $MGR -m ispmgr user.edit elid="$U" > "$WORK/user.txt"
  kv() { sed -n "s/^$1=//p" "$WORK/user.txt"; }
  un() { [ "$1" = - ] && echo "" || echo "$1"; }
  check "panel preset" "$p" "$(kv preset)"
  check "panel limits sites/mail/dbs" "$(un "$(tsv "$p" sites)")/$(un "$(tsv "$p" mail)")/$(un "$(tsv "$p" dbs)")" \
    "$(kv limit_webdomains)/$(kv limit_emails)/$(kv limit_db)"
  check "panel disk limit (MB)" "$(( $(tsv "$p" disk) * 1024 ))" "$(kv limit_quota)"
  read -r _ speed pmem _ ep nproc io _ < <(lvectl list-user | awk -v u="$U" '$1 == u')
  check "LVE cpu/ram/ep/nproc/io" "$(tsv "$p" cpu)/$(tsv "$p" ram)M/$(tsv "$p" ep)/$(tsv "$p" nproc)/$(tsv "$p" io)" \
    "$speed/$pmem/$ep/$nproc/$io"
  hard_kb=$(xfs_quota -x -c "report -g -b -n -N" / | awk -v id="#$(id -g "$U")" '$1 == id {print $4}')
  check "XFS disk quota (KB, group)" "$(( $(tsv "$p" disk) * 1024 * 1024 ))" "$hard_kb"
  check "XFS inode quota (user)" "$(tsv "$p" inodes)" \
    "$(xfs_quota -x -c "report -u -i -n -N" / | awk -v id="#$uid" '$1 == id {print $4}')"
  check "uid 1000 still has no quota" "0 0 0 0" "$(xfs_quota -x -c 'report -u -b -i -n -N' / | awk '$1 == "#1000" {print $3, $4, $8, $9}')"

  # -- the customer sets a panel password and logs in
  code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/hosting/accounts/$ACC_ID/password" "${CH[@]}")
  check "customer sets panel password" 200 "$code"
  PANEL_PW=$(json .password)
  check "panel login with it" ok "$(panel_login "$U" "$PANEL_PW")"

  # -- disk quota: fill to 64 MB below the limit, then write 128 MB more
  used_kb=$(xfs_quota -x -c "report -g -b -n -N" / | awk -v id="#$(id -g "$U")" '$1 == id {print $2}')
  fill=$(( (hard_kb - used_kb - 65536) * 1024 ))
  runuser -u "$U" -- fallocate -l "$fill" "$home/e2e-fill" 2> "$WORK/err" \
    && ok "write up to the limit ($((fill / 1048576)) MB)" || bad "fill below the limit failed: $(cat "$WORK/err")"
  if runuser -u "$U" -- dd if=/dev/zero of="$home/e2e-over" bs=1M count=128 conv=fsync status=none 2> "$WORK/err"; then
    bad "wrote 128 MB past the $(tsv "$p" disk) GB limit"
  else
    grep -q 'Disk quota exceeded' "$WORK/err" && ok "write past the limit refused: Disk quota exceeded" \
      || bad "write past the limit failed differently: $(cat "$WORK/err")"
  fi
  runuser -u "$U" -- rm -f "$home/e2e-fill" "$home/e2e-over"

  # -- inode quota: create empty files until refused
  ino_used=$(xfs_quota -x -c "report -u -i -n -N" / | awk -v id="#$uid" '$1 == id {print $2}')
  made=$(runuser -u "$U" -- python3 -I -c '
import errno, os, sys
d = sys.argv[1]; os.mkdir(d); n = 0
try:
    while True:
        os.close(os.open(f"{d}/{n}", os.O_CREAT | os.O_WRONLY, 0o600)); n += 1
except OSError as e:
    print(n, errno.errorcode.get(e.errno))' "$home/e2e-inodes" 2>&1)
  check "file creation stops at the inode limit" "$(( $(tsv "$p" inodes) - ino_used - 1 )) EDQUOT" "$made"
  runuser -u "$U" -- rm -rf "$home/e2e-inodes"

  # -- suspend / resume / terminate (support staff, admin.xosting.net)
  code=$(req "$MY_ORIGIN" "$CJAR" POST "/api/v1/hosting/accounts/$ACC_ID/suspend" "${CH[@]}")
  check "customer cannot suspend" 403 "$code"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/hosting/accounts/$ACC_ID/suspend" "${AH[@]}")
  check "staff suspends" "200 suspended" "$code $(json .status)"
  check "panel user disabled" off "$($MGR -m ispmgr user | grep -oP "(?<=^name=$U ).*" | grep -oP '(?<=active=)\S+')"
  [ "$(panel_login "$U" "$PANEL_PW")" != ok ] && ok "panel login refused while suspended" || bad "suspended user can log in"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" POST "/api/v1/hosting/accounts/$ACC_ID/resume" "${AH[@]}")
  check "staff resumes" "200 active" "$code $(json .status)"
  check "panel login works again" ok "$(panel_login "$U" "$PANEL_PW")"
  code=$(req "$ADMIN_ORIGIN" "$AJAR" DELETE "/api/v1/hosting/accounts/$ACC_ID" "${AH[@]}")
  check "staff terminates" "200 terminated" "$code $(json .status)"
  id "$U" > /dev/null 2>&1 && bad "system user $U still exists" || ok "system user removed"
  $MGR -m ispmgr user | grep -q "^name=$U " && bad "panel user $U still exists" || ok "panel user removed"
  lvectl list-user | awk -v u="$U" '$1 == u' | grep -q . && bad "LVE of $U still exists" || ok "LVE removed"
  [ -z "$(for t in u g; do xfs_quota -x -c "report -$t -b -i -n -N" /; done |
         awk -v id="#$uid" '$1 == id && ($4 > 0 || $9 > 0)')" ] \
    && ok "quota limits removed" || bad "quota limits of uid $uid left"
  req "$MY_ORIGIN" "$CJAR" GET /api/v1/hosting/accounts "${CH[@]}" > /dev/null
  check "customer sees it terminated" terminated "$(jq -r --arg i "$ACC_ID" '.items[] | select(.id == $i) | .status' "$WORK/body")"
done

echo
echo "RESULT: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
