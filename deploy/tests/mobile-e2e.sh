#!/usr/bin/env bash
# End-to-end check of m.xosting.net (the mobile panel) against the real stack: a new
# customer buys hosting, then every section of the panel is used through
# https://m.xosting.net/api/ exactly as the app does: files (through fsagent, as the
# hosting user), sites and PHP, databases, FTP, cron, mail, usage and the activity feed.
# Also checks what must be refused: no token, someone else's account, paths outside the
# home directory, protected folders.
#
#   deploy/tests/mobile-e2e.sh                  API only
#   SHOTS=<dir> deploy/tests/mobile-e2e.sh      then the app in a phone browser: sign-in
#                                               through auth.xosting.net, every page in both
#                                               themes (screenshots, console errors, failed
#                                               requests, horizontal overflow) and the
#                                               "Mobile panel" button on my.xosting.net
#
# Creates one customer (e2e-mobile-*@example.com) and deletes it, its ISPmanager user and
# every record at the end (KEEP=1 keeps it).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
M="${MOBILE:-https://m.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
MGR=/usr/local/mgr5/sbin/mgrctl
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"

WORK="$(mktemp -d)"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  ok    %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); printf '  FAIL  %s  (%s)\n' "$1" "${2:-}"; }
# check NAME WANT GOT
check() { [ "$2" = "$3" ] && ok "$1" || bad "$1" "want $2, got $3: $(head -c 300 "$WORK/body" 2>/dev/null)$(cat "$WORK/curl.err" 2>/dev/null)"; }
req() {
  local method="$1" url="$2"; shift 2
  : > "$WORK/body"  # a request that never completes must not show the previous answer
  curl -sS -o "$WORK/body" -w '%{http_code}' -X "$method" "$url" -H "Origin: $M" "$@" 2> "$WORK/curl.err"
}
json() { jq -r "$1" "$WORK/body"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }

TS=$(date +%s)
EMAIL="e2e-mobile-$TS@example.com"; PASSWORD="E2e-$(openssl rand -hex 12)"; USER_ID=""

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
    echo "test customer and its records deleted"
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

# ------------------------------------------------------------------ customer + hosting
curl -sS -o "$WORK/body" -X POST "$API/api/v1/auth/register" -H "Origin: $AUTH_ORIGIN" \
  -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"first_name\":\"Mobil\",\"last_name\":\"Test\",\"client\":\"customer\"}"
USER_ID=$(json '.user.id // .id // empty')
[ -n "$USER_ID" ] || { echo "registration failed: $(head -c 300 "$WORK/body")"; exit 1; }
sql auth_db "update accounts_user set email_verified=true where id='$USER_ID'" > /dev/null
req POST "$API/api/v1/auth/token" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"client\":\"customer\"}" > /dev/null
TOKEN=$(json .access)
H=(-H "Authorization: Bearer $TOKEN")
"${DC[@]}" exec -T -e "U=$USER_ID" billing-service python manage.py shell -c '
import os
from decimal import Decimal
from django.db import transaction
from apps.billing import wallet
from apps.billing.models import WalletTransaction
with transaction.atomic():
    w = wallet._locked_wallet(os.environ["U"])
    wallet._post(w, kind=WalletTransaction.Kind.ADJUSTMENT, amount=Decimal("100000"), description="mobile-e2e")
' < /dev/null > /dev/null 2>&1
req POST "$API/api/v1/billing/subscriptions" "${H[@]}" -H 'Content-Type: application/json' \
  -d '{"plan_code":"hosting-standard","billing_cycle":"monthly","resource_ref":"xs.xosting.net"}' > /dev/null
SUB=$(json .subscription.id)
req POST "$API/api/v1/billing/invoices/$(json .invoice.id)/pay-with-balance" "${H[@]}" > /dev/null
for _ in $(seq 120); do
  req GET "$API/api/v1/hosting/accounts" "${H[@]}" > /dev/null
  [ "$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .status' "$WORK/body")" = active ] && break
  sleep 2
done
ACC=$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .id' "$WORK/body")
PUSER=$(jq -r --arg s "$SUB" '.items[] | select(.subscription_id == $s) | .panel_username' "$WORK/body")
[ -n "$ACC" ] && id "$PUSER" > /dev/null 2>&1 || { echo "hosting was not provisioned"; exit 1; }
echo "customer ready: hosting $ACC ($PUSER)"
P="$M/api/panel/v1/accounts/$ACC"
I="$M/api/insights/v1/accounts/$ACC"
JS=(-H 'Content-Type: application/json')

echo "== access"
check "no token is refused"                 401 "$(req GET "$P")"
check "a forged token is refused"           401 "$(req GET "$P" -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.x')"
check "someone else's account is hidden"    404 "$(req GET "$M/api/panel/v1/accounts/00000000-0000-0000-0000-000000000001" "${H[@]}")"
check "overview"                            200 "$(req GET "$P" "${H[@]}")"
check "usage"                               200 "$(req GET "$P/usage" "${H[@]}")"
[ "$(json '[.items[]? // .[]? | select(.key=="limit_quota")] | length')" -ge 1 ] 2>/dev/null && ok "usage has the disk quota" || bad "usage has the disk quota" "$(head -c 200 "$WORK/body")"

echo "== files (fsagent, as $PUSER)"
check "list home"                           200 "$(req GET "$P/files?path=/" "${H[@]}")"
check "mkdir"                               201 "$(req POST "$P/files/mkdir" "${H[@]}" "${JS[@]}" -d '{"path":"/e2e"}')"
check "save a new file"                     200 "$(req PUT "$P/files/content" "${H[@]}" "${JS[@]}" -d '{"path":"/e2e/hello.php","content":"<?php echo \"salom\";\n","create":true}')"
check "read it back"                        200 "$(req GET "$P/files/content?path=/e2e/hello.php" "${H[@]}")"
[ "$(json .content)" = '<?php echo "salom";' ] && ok "content matches" || bad "content matches" "$(json .content)"
[ "$(stat -c %U "/var/www/$PUSER/data/e2e/hello.php")" = "$PUSER" ] && ok "file belongs to the hosting user" || bad "file belongs to the hosting user" "$(stat -c %U "/var/www/$PUSER/data/e2e/hello.php")"
head -c 300000 /dev/urandom > "$WORK/blob.bin"
check "upload"                              201 "$(req PUT "$P/files/upload?path=/e2e/blob.bin" "${H[@]}" --data-binary "@$WORK/blob.bin" -H 'Content-Type: application/octet-stream')"
check "download is byte-identical"          200 "$(curl -sS -o "$WORK/down.bin" -w '%{http_code}' "$P/files/download?path=/e2e/blob.bin" "${H[@]}")"
cmp -s "$WORK/blob.bin" "$WORK/down.bin" && ok "uploaded = downloaded" || bad "uploaded = downloaded"
check "upload refuses to overwrite"         409 "$(req PUT "$P/files/upload?path=/e2e/blob.bin" "${H[@]}" --data-binary "@$WORK/blob.bin")"
check "copy"                                204 "$(req POST "$P/files/copy" "${H[@]}" "${JS[@]}" -d '{"from":"/e2e/hello.php","to":"/e2e/copy.php"}')"
[ -f "/var/www/$PUSER/data/e2e/copy.php" ] && ok "copy is on disk" || bad "copy is on disk"
check "rename"                              204 "$(req POST "$P/files/rename" "${H[@]}" "${JS[@]}" -d '{"from":"/e2e/hello.php","to":"/e2e/index.php"}')"
check "chmod"                               204 "$(req POST "$P/files/chmod" "${H[@]}" "${JS[@]}" -d '{"path":"/e2e/index.php","mode":"0640"}')"
[ "$(stat -c %a "/var/www/$PUSER/data/e2e/index.php")" = 640 ] && ok "mode is 640 on disk" || bad "mode is 640 on disk"
check "zip"                                 201 "$(req POST "$P/files/zip" "${H[@]}" "${JS[@]}" -d '{"paths":["/e2e/index.php","/e2e/blob.bin"],"dest":"/e2e/pack.zip"}')"
check "extract"                             200 "$(req POST "$P/files/extract" "${H[@]}" "${JS[@]}" -d '{"archive":"/e2e/pack.zip","dest":"/e2e/unpacked"}')"
cmp -s "$WORK/blob.bin" "/var/www/$PUSER/data/e2e/unpacked/blob.bin" && ok "zip round trip is byte-identical" || bad "zip round trip is byte-identical"
# "/../../etc/passwd" is resolved inside the home directory, where it does not exist
check "../ stays inside the home"           404 "$(req GET "$P/files/content?path=/../../../etc/passwd" "${H[@]}")"
ln -s /etc/shadow "/var/www/$PUSER/data/e2e/evil" && chown -h "$PUSER:" "/var/www/$PUSER/data/e2e/evil"
code=$(req GET "$P/files/content?path=/e2e/evil" "${H[@]}")
[ "$code" = 403 ] || [ "$code" = 400 ] && ! grep -q 'root:' "$WORK/body" && ok "symlink to /etc/shadow is refused ($code)" || bad "symlink to /etc/shadow is refused" "$code"
check "protected folder cannot be deleted"  403 "$(req POST "$P/files/delete" "${H[@]}" "${JS[@]}" -d '{"paths":["/www"]}')"
check "delete"                              200 "$(req POST "$P/files/delete" "${H[@]}" "${JS[@]}" -d '{"paths":["/e2e"]}')"
[ ! -e "/var/www/$PUSER/data/e2e" ] && ok "gone from disk" || bad "gone from disk"

echo "== sites"
SITE="${SITE:-e2e-$TS.example.com}"
check "list"                                200 "$(req GET "$P/sites" "${H[@]}")"
check "the hosting's own site runs PHP 7.4"  "7.4" "$(json '.items[0].php_version' | cut -d. -f1,2)"
check "create"                              201 "$(req POST "$P/sites" "${H[@]}" "${JS[@]}" -d "{\"name\":\"$SITE\"}")"
check "details"                             200 "$(req GET "$P/sites/$SITE" "${H[@]}")"
check "a new site runs PHP 7.4 by default"   "7.4" "$(json .php_version)"
OTHER=$(json '[.php_versions[]?.key] | map(select(. != "'"$(json .php_version)"'")) | first // empty')
if [ -n "$OTHER" ]; then
  check "change PHP to $OTHER"              200 "$(req PATCH "$P/sites/$SITE" "${H[@]}" "${JS[@]}" -d "{\"php_version\":\"$OTHER\"}")"
  req GET "$P/sites/$SITE" "${H[@]}" > /dev/null
  check "PHP version stuck"                 "$OTHER" "$(json .php_version)"
fi
check "gzip off"                            200 "$(req PATCH "$P/sites/$SITE" "${H[@]}" "${JS[@]}" -d '{"gzip":false}')"
req GET "$P/sites/$SITE" "${H[@]}" > /dev/null
check "gzip is off"                         false "$(json .gzip)"
check "a bad domain is rejected"            400 "$(req POST "$P/sites" "${H[@]}" "${JS[@]}" -d '{"name":"../etc"}')"
check "suspend"                             204 "$(req POST "$P/sites/$SITE/suspend" "${H[@]}")"
check "resume"                              204 "$(req POST "$P/sites/$SITE/resume" "${H[@]}")"

echo "== ssl"
check "overview"                            200 "$(req GET "$P/ssl" "${H[@]}")"
[ "$(json '[.sites[] | select(.name == "'"$SITE"'")] | length')" = 1 ] && ok "the site is listed" || bad "the site is listed"
grep -q "PRIVATE" "$WORK/body" && bad "no key in the overview" || ok "no key in the overview"
check "Let's Encrypt refused while DNS points elsewhere" 409 "$(req POST "$P/ssl/letsencrypt" "${H[@]}" "${JS[@]}" -d "{\"site\":\"$SITE\"}")"
check "  ... saying so"                     dns_not_pointing "$(json .error.code)"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$WORK/own.key" -out "$WORK/own.crt" -days 30 -subj "/CN=$SITE" -addext "subjectAltName=DNS:$SITE,DNS:www.$SITE" 2>/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$WORK/other.key" -out "$WORK/other.crt" -days 30 -subj "/CN=$SITE" 2>/dev/null
own() { jq -n --rawfile c "$WORK/own.crt" --rawfile k "$1" --arg s "$SITE" '{certificate:$c, key:$k, site:$s, name:"e2e_own"}'; }
check "a key that does not match is refused" 400 "$(req POST "$P/ssl/certificates" "${H[@]}" "${JS[@]}" -d "$(own "$WORK/other.key")")"
check "  ... on the key field"              mismatch "$(json .error.details.key)"
check "own certificate uploaded and put on the site" 201 "$(req POST "$P/ssl/certificates" "${H[@]}" "${JS[@]}" -d "$(own "$WORK/own.key")")"
grep -q "PRIVATE" "$WORK/body" && bad "the key is not echoed" || ok "the key is not echoed"
req GET "$P/ssl" "${H[@]}" > /dev/null
check "the site uses it"                    e2e_own "$(json '.sites[] | select(.name == "'"$SITE"'") | .certificate')"
check "a certificate in use cannot be deleted" 409 "$(req DELETE "$P/ssl/certificates/e2e_own" "${H[@]}")"
spare=$(jq -n --rawfile c "$WORK/own.crt" --rawfile k "$WORK/own.key" '{certificate:$c, key:$k, name:"e2e_spare"}')
check "a certificate kept for later"        201 "$(req POST "$P/ssl/certificates" "${H[@]}" "${JS[@]}" -d "$spare")"
check "put on the site"                     204 "$(req POST "$P/ssl/certificates/e2e_spare/assign" "${H[@]}" "${JS[@]}" -d "{\"site\":\"$SITE\"}")"
req GET "$P/ssl" "${H[@]}" > /dev/null
check "the site switched to it"             e2e_spare "$(json '.sites[] | select(.name == "'"$SITE"'") | .certificate')"
check "the now unused one deleted"          204 "$(req DELETE "$P/ssl/certificates/e2e_own" "${H[@]}")"

echo "== databases"
DBPW="Db-$(openssl rand -hex 10)A1"
check "create"                              201 "$(req POST "$P/databases" "${H[@]}" "${JS[@]}" -d "{\"name\":\"shop\",\"password\":\"$DBPW\"}")"
DB=$(json .name)
[ "$DB" = "${PUSER}_shop" ] && ok "name is prefixed with the hosting user" || bad "name is prefixed" "$DB"
check "listed"                              200 "$(req GET "$P/databases" "${H[@]}")"
[ "$(json '[.items[] | select(.name == "'"$DB"'")] | length')" = 1 ] && ok "database in the list" || bad "database in the list"
check "change password"                     204 "$(req POST "$P/databases/$DB/password" "${H[@]}" "${JS[@]}" -d "{\"password\":\"N$DBPW\"}")"
check "weak password rejected"              400 "$(req POST "$P/databases" "${H[@]}" "${JS[@]}" -d '{"name":"weak","password":"123"}')"
# phpMyAdmin: a one-time link, redeemed without a token, signs in on the server
check "phpMyAdmin link"                     200 "$(req POST "$P/databases/$DB/phpmyadmin" "${H[@]}")"
LINK=$(json .url)
if grep -q "$DBPW" "$WORK/body"; then bad "phpMyAdmin link carries no password"; else ok "phpMyAdmin link carries no password"; fi
PMA_JAR="$WORK/pma.jar"; rm -f "$PMA_JAR"
LOC=$(curl -sS -o /dev/null -c "$PMA_JAR" -w '%{redirect_url}' "$M$LINK")
case "$LOC" in *"/dbadmin/index.php"*"db=$DB"*) ok "the link signs in and opens the database" ;; *) bad "the link signs in" "$LOC" ;; esac
grep -q "pmaAuth-1" "$PMA_JAR" && ok "phpMyAdmin session cookie set" || bad "phpMyAdmin session cookie set"
curl -sS -b "$PMA_JAR" -o "$WORK/pma.html" "$LOC"
grep -q "$DB" "$WORK/pma.html" && ! grep -q 'id="input_username"' "$WORK/pma.html" \
  && ok "phpMyAdmin shows the database, signed in" || bad "phpMyAdmin shows the database"
AGAIN=$(curl -sS -o /dev/null -w '%{redirect_url}' "$M$LINK")
case "$AGAIN" in *"dbadmin=expired"*) ok "the link works once" ;; *) bad "the link works once" "$AGAIN" ;; esac
check "phpMyAdmin link needs a token"       401 "$(curl -sS -o "$WORK/body" -w '%{http_code}' -X POST "$M/api/panel/v1/accounts/$ACC/databases/$DB/phpmyadmin" -H "Origin: $M")"
check "delete"                              204 "$(req DELETE "$P/databases/$DB" "${H[@]}")"

echo "== ftp"
check "create"                              201 "$(req POST "$P/ftp" "${H[@]}" "${JS[@]}" -d "{\"name\":\"deploy\",\"home\":\"/www\",\"password\":\"$DBPW\"}")"
FTPU=$(json .name)
check "change password"                     204 "$(req POST "$P/ftp/$FTPU/password" "${H[@]}" "${JS[@]}" -d "{\"password\":\"N$DBPW\"}")"
check "delete"                              204 "$(req DELETE "$P/ftp/$FTPU" "${H[@]}")"

echo "== cron"
check "create"                              201 "$(req POST "$P/cron" "${H[@]}" "${JS[@]}" -d '{"command":"/usr/bin/true","schedule":"*/15 * * * *","description":"e2e"}')"
JOB=$(json .id)
check "disable"                             200 "$(req PATCH "$P/cron/$JOB" "${H[@]}" "${JS[@]}" -d '{"active":false}')"
check "is disabled"                         false "$(json .active)"
check "enable"                              200 "$(req PATCH "$P/cron/$JOB" "${H[@]}" "${JS[@]}" -d '{"active":true}')"
check "a bad schedule is rejected"          400 "$(req POST "$P/cron" "${H[@]}" "${JS[@]}" -d '{"command":"id","schedule":"* * * *"}')"
check "delete"                              204 "$(req DELETE "$P/cron/$JOB" "${H[@]}")"

echo "== mail"
check "add domain"                          201 "$(req POST "$P/mail/domains" "${H[@]}" "${JS[@]}" -d "{\"name\":\"$SITE\"}")"
check "add mailbox"                         201 "$(req POST "$P/mail/boxes" "${H[@]}" "${JS[@]}" -d "{\"address\":\"info@$SITE\",\"password\":\"$DBPW\",\"quota_mb\":100}")"
check "mailbox listed"                      200 "$(req GET "$P/mail/boxes" "${H[@]}")"
[ "$(json '[.items[] | select(.address == "info@'"$SITE"'")] | length')" = 1 ] && ok "mailbox in the list" || bad "mailbox in the list"
check "change password"                     204 "$(req POST "$P/mail/boxes/info@$SITE/password" "${H[@]}" "${JS[@]}" -d "{\"password\":\"N$DBPW\"}")"
check "delete mailbox"                      204 "$(req DELETE "$P/mail/boxes/info@$SITE" "${H[@]}")"
check "delete domain"                       204 "$(req DELETE "$P/mail/domains/$SITE" "${H[@]}")"

echo "== site removal"
check "delete site"                         204 "$(req DELETE "$P/sites/$SITE" "${H[@]}")"

echo "== insights"
sleep 3
check "activity feed"                       200 "$(req GET "$I/activity?limit=50" "${H[@]}")"
n=$(json '.items | length')
[ "$n" -ge 10 ] && ok "activity recorded ($n events)" || bad "activity recorded" "$n events"
check "usage history"                       200 "$(req GET "$I/usage/history?days=30" "${H[@]}")"
check "someone else's activity is hidden"   404 "$(req GET "$M/api/insights/v1/accounts/00000000-0000-0000-0000-000000000001/activity" "${H[@]}")"

if [ -n "${SHOTS:-}" ]; then
  echo "== phone browser"
  mkdir -p "$SHOTS"
  # something to look at: a site, a folder, a database and a cron job
  req POST "$P/sites" "${H[@]}" "${JS[@]}" -d "{\"name\":\"$SITE\"}" > /dev/null
  req POST "$P/files/mkdir" "${H[@]}" "${JS[@]}" -d '{"path":"/www/'"$SITE"'/assets"}' > /dev/null
  req PUT "$P/files/content" "${H[@]}" "${JS[@]}" -d '{"path":"/www/'"$SITE"'/index.php","content":"<?php phpinfo();\n"}' > /dev/null
  req POST "$P/databases" "${H[@]}" "${JS[@]}" -d "{\"name\":\"blog\",\"password\":\"$DBPW\"}" > /dev/null
  req POST "$P/cron" "${H[@]}" "${JS[@]}" -d '{"command":"php ~/www/'"$SITE"'/artisan schedule:run","schedule":"* * * * *","description":"Laravel"}' > /dev/null
  cat > "$WORK/ui.js" <<'JS'
const { chromium, devices } = require('playwright');
const E = process.env;
const pages = ['', '/files', '/files?path=%2F', '/sites', '/sites/' + E.SITE, '/databases', '/ftp', '/cron', '/mail', '/webhook', '/ssl', '/activity', '/more'];
(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ ...devices['iPhone 13'], locale: 'uz-UZ' });
  const p = await ctx.newPage();
  const problems = [];
  let watching = false; // signed out, the refresh call answers 401 by design
  p.on('console', (m) => watching && m.type() === 'error' && problems.push('console: ' + m.text().slice(0, 200)));
  p.on('pageerror', (e) => problems.push('page error: ' + e.message.slice(0, 200)));
  p.on('response', (r) => watching && r.status() >= 400 && r.url().includes('/api/') && problems.push(`${r.status()} ${r.url()} (on ${p.url()})`));

  // signed out: a welcome screen whose button goes to auth.xosting.net and back
  await p.goto(E.M + '/', { waitUntil: 'networkidle' });
  await Promise.all([p.waitForURL((u) => u.href.startsWith(E.AUTH), { timeout: 15000 }), p.getByRole('button', { name: /kirish/i }).or(p.getByRole('link', { name: /kirish/i })).first().click()]);
  await p.waitForLoadState('networkidle');
  if (!decodeURIComponent(p.url()).includes(E.M)) problems.push('sign-in page does not return to the panel: ' + p.url());
  await p.fill('input[type=email]', E.EMAIL);
  await p.fill('input[type=password]', E.PASSWORD);
  await Promise.all([p.waitForURL((u) => u.href.startsWith(E.M + '/a/'), { timeout: 30000 }), p.keyboard.press('Enter')]);
  await p.waitForLoadState('networkidle');
  watching = true;
  console.log('  ok    signed in and landed on ' + new URL(p.url()).pathname);

  // the Files tab opens the sites folder (www), where the site's folder is
  await p.goto(E.M + '/a/' + E.ACC + '/files', { waitUntil: 'networkidle' });
  await p.getByText(E.SITE, { exact: true }).first().waitFor({ timeout: 10000 })
    .then(() => console.log('  ok    Files opens in www, the site folder is listed'))
    .catch(() => problems.push('Files tab does not open in www'));
  await p.getByRole('navigation', { name: 'Path' }).getByRole('button').first().click();
  await p.waitForLoadState('networkidle');
  await p.getByText('www', { exact: true }).first().waitFor({ timeout: 10000 })
    .then(() => console.log('  ok    the home button still opens the home folder'))
    .catch(() => problems.push('home breadcrumb does not open the home folder: ' + p.url()));

  for (const theme of ['light', 'dark']) {
    await ctx.addCookies([{ name: 'xosting-theme', value: theme, domain: '.xosting.net', path: '/' }]);
    for (const path of pages) {
      await p.goto(E.M + '/a/' + E.ACC + path, { waitUntil: 'networkidle' });
      await p.waitForTimeout(400);
      const wide = await p.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      if (wide > 1) problems.push(`${theme} ${path || '/'}: ${wide}px horizontal overflow`);
      const name = (path || '/home').replace(/[^a-z0-9]+/gi, '-').replace(/^-|-$/g, '');
      await p.screenshot({ path: `/out/${theme}-${name}.png`, fullPage: true });
      await p.evaluate(() => window.scrollTo(0, 0));
      await p.screenshot({ path: `/out/screen-${theme}-${name}.png` });
    }
  }
  // the create sheet in the file manager
  await p.goto(E.M + '/a/' + E.ACC + '/files', { waitUntil: 'networkidle' });
  await p.getByRole('button', { name: /yaratish|create/i }).first().click().catch(() => problems.push('no create button in files'));
  await p.waitForTimeout(500);
  await p.screenshot({ path: '/out/dark-files-create-sheet.png' });

  // Telegram webhook: the token goes to api.telegram.org only (a well-formed fake one here)
  const fake = '123456789:AAFakeTokenForTheMobileE2eCheck_0000';
  const leaks = [];
  const spy = (r) => { if (r.url().includes(fake) && !r.url().startsWith('https://api.telegram.org/')) leaks.push(r.url()); if ((r.postData() || '').includes(fake)) leaks.push('body to ' + r.url()); };
  p.on('request', spy);
  await p.goto(E.M + '/a/' + E.ACC + '/webhook', { waitUntil: 'networkidle' });
  watching = false; // Telegram answers 401 to the fake token, which the browser logs
  await p.fill('input[type=password]', fake);
  const [tg] = await Promise.all([
    p.waitForResponse((r) => r.url().startsWith('https://api.telegram.org/bot' + fake + '/'), { timeout: 15000 }),
    p.getByRole('button', { name: /botni ulash|connect bot/i }).click(),
  ]);
  await p.getByText(/Telegram bu tokenni qabul qilmadi|did not accept this token/).first().waitFor({ timeout: 15000 })
    .then(() => console.log(`  ok    webhook: Telegram answered ${tg.status()} straight to the phone, error shown`))
    .catch(() => problems.push('webhook: no error shown for a rejected token'));
  await p.screenshot({ path: '/out/webhook-rejected-token.png' });
  p.off('request', spy);
  watching = true;
  if (leaks.length) problems.push('bot token sent elsewhere: ' + leaks.join(', '));
  else console.log('  ok    webhook: the bot token went to api.telegram.org only');

  // my.xosting.net: the hosting card opens this hosting in the mobile panel
  await p.goto(E.MY + '/dashboard/services', { waitUntil: 'networkidle' });
  const mobile = p.getByRole('link', { name: /mobil panel|mobile panel/i }).first();
  if (await mobile.count() === 0) problems.push('no mobile panel button on my.xosting.net');
  else {
    const href = await mobile.getAttribute('href');
    if (href !== E.M + '/a/' + E.ACC) problems.push('mobile panel button goes to ' + href);
    const [tab] = await Promise.all([ctx.waitForEvent('page'), mobile.click()]);
    await tab.waitForLoadState('networkidle');
    await tab.getByText(/Assalomu alaykum|Hello|Здравствуйте/).first().waitFor({ timeout: 15000 })
      .then(() => console.log('  ok    my.xosting.net button opens this hosting in the mobile panel'))
      .catch(() => problems.push('mobile panel tab did not open the hosting: ' + tab.url()));
    await p.screenshot({ path: '/out/my-services-mobile-button.png' });
    await tab.close();
  }

  // sign out ends the session
  await p.goto(E.M + '/a/' + E.ACC + '/more', { waitUntil: 'networkidle' });
  watching = false; // after sign out the refresh call is expected to fail
  await p.getByRole('button', { name: /chiqish|sign out/i }).click();
  await p.waitForTimeout(1500);
  await p.goto(E.M + '/', { waitUntil: 'networkidle' });
  if (await p.getByRole('button', { name: /kirish/i }).or(p.getByRole('link', { name: /kirish/i })).count() === 0) problems.push('still signed in after sign out: ' + p.url());
  else console.log('  ok    sign out ends the session');

  await b.close();
  for (const x of problems) console.log('  FAIL  ' + x);
  console.log(`  ui problems: ${problems.length}`);
  process.exit(problems.length ? 1 : 0);
})().catch((e) => { console.log('  FAIL  ' + e.message); process.exit(1); });
JS
  if docker run --rm --network host -v "$WORK:/w" -v "$(readlink -f "$SHOTS"):/out" -w /w \
      -e M="$M" -e MY="${MY_ORIGIN:-https://my.xosting.net}" -e AUTH="$AUTH_ORIGIN" -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e ACC="$ACC" -e SITE="$SITE" \
      "$PLAYWRIGHT_IMAGE" sh -c 'npm i -s playwright@1.58.0 > /dev/null 2>&1 && node ui.js' < /dev/null; then
    ok "phone browser: no problems (screenshots in $SHOTS)"
  else
    bad "phone browser" "see the lines above"
  fi
fi

echo
echo "passed $PASS, failed $FAIL"
[ "$FAIL" -eq 0 ]
