#!/usr/bin/env bash
# E-mail confirmation by code, end to end on the live stack with real mail:
#   sign up in a browser -> the code page opens -> the code e-mail is delivered over SMTP
#   (to the local mailbox no-reply@xosting.net, read from its Maildir) -> a wrong code is
#   refused -> the right code opens the dashboard without the reminder -> the welcome e-mail
#   arrives -> the free trial is now offered.
# The customer and the test e-mails are deleted at the end (KEEP=1 keeps them).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
EMAIL="${EMAIL:-no-reply@xosting.net}"
MAILDIR="${MAILDIR:-/var/www/xosting/data/email/xosting.net/no-reply/.maildir}"

WORK="$(mktemp -d)"; chmod 755 "$WORK"
PASS=0; FAIL=0
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
check() { local name="$1" want="$2" got="$3"; [ "$got" = "$want" ] && ok "$name ($got)" || bad "$name: want $want, got $got"; }
sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }
PASSWORD="E2e-$(openssl rand -hex 12)"
START=$(date +%s)
touch -d "@$START" "$WORK/start"

if [ "$(sql auth_db "select count(*) from accounts_user where email='$EMAIL'")" != 0 ]; then
  echo "an account with $EMAIL already exists; refusing to touch it"; exit 1
fi

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" != 1 ]; then
    echo "== clean-up"
    local id
    id=$(sql auth_db "select id from accounts_user where email='$EMAIL'")
    if [ -n "$id" ]; then
      sql billing_db "delete from billing_wallet where user_id='$id'" > /dev/null
      sql auth_db "begin;
        delete from token_blacklist_blacklistedtoken where token_id in
          (select id from token_blacklist_outstandingtoken where user_id='$id');
        delete from token_blacklist_outstandingtoken where user_id='$id';
        delete from accounts_user where id='$id';
        commit;" > /dev/null
    fi
    # only the messages this run produced (newer than the start, from our sender)
    local n=0
    while IFS= read -r f; do
      grep -q '^From: .*no-reply@xosting.net' "$f" && { rm -f "$f"; n=$((n + 1)); }
    done < <(find "$MAILDIR/new" "$MAILDIR/cur" -type f -newer "$WORK/start" 2>/dev/null)
    echo "  customer deleted ($(sql auth_db "select count(*) from accounts_user where email='$EMAIL'") left), $n test e-mail(s) removed"
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== sign up in a browser, confirm with the e-mailed code"
cat > "$WORK/ui.js" <<'JS'
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');
const START = Number(process.env.START) * 1000;
// newest delivered message (after START) whose subject matches, as raw text
const mail = async (pattern, timeout = 60000) => {
  const until = Date.now() + timeout;
  while (Date.now() < until) {
    for (const dir of ['/mail/new', '/mail/cur']) {
      for (const name of fs.readdirSync(dir)) {
        const file = path.join(dir, name);
        if (fs.statSync(file).mtimeMs < START - 1000) continue;
        const raw = fs.readFileSync(file, 'utf8');
        const subject = (raw.match(/^Subject: (.*)$/m) || [])[1] || '';
        const decoded = subject.replace(/=\?utf-8\?q\?(.*?)\?=/gi, (_, q) =>
          decodeURIComponent(q.replace(/_/g, ' ').replace(/=([0-9A-F]{2})/gi, '%$1')));
        if (pattern.test(decoded)) return { raw, subject: decoded, file: name };
      }
    }
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error('no e-mail matching ' + pattern);
};
(async () => {
  const out = {};
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1280, height: 900 } });
  await p.goto(process.env.AUTH + '/register', { waitUntil: 'networkidle' });
  await p.fill('#fullName', 'Email Sinov');
  await p.fill('#email', process.env.EMAIL);
  await p.fill('#phone', '901234567');
  await p.fill('#password', process.env.PASSWORD);
  await p.fill('#confirmPassword', process.env.PASSWORD);
  await p.check('#terms');
  await p.click('button[type=submit]');
  await p.waitForURL(/\/verify-email/, { timeout: 20000 });
  await p.locator('#code').waitFor({ timeout: 20000 });
  out.page = (await p.locator('main, body').first().innerText()).includes(process.env.EMAIL);
  await p.screenshot({ path: '/out/verify-page.png' });

  const message = await mail(/tasdiqlash kodi/);
  const code = (message.raw.match(/^(\d{6})\r?$/m) || [])[1];
  out.code = !!code && message.subject.startsWith(code);
  out.codeFile = message.file;
  const wrong = code === '000000' ? '111111' : '000000';
  await p.fill('#code', wrong);
  await p.getByText(/Kod noto.g.ri/).waitFor({ timeout: 15000 });
  out.wrong = true;
  await p.screenshot({ path: '/out/verify-wrong.png' });

  await p.fill('#code', code);
  await p.waitForURL((u) => new URL(u).hostname === new URL(process.env.MY).hostname, { timeout: 30000 });
  await p.waitForLoadState('networkidle');
  await p.waitForTimeout(1500);
  out.banner = await p.getByText('Emailingizni tasdiqlang.').count();
  await p.screenshot({ path: '/out/verify-dashboard.png' });
  const welcome = await mail(/xush kelibsiz/);
  out.welcome = /24 soat bepul/.test(welcome.raw.replace(/=\r?\n/g, ''));
  console.log(JSON.stringify(out));
  await b.close();
})().catch((e) => { console.log(JSON.stringify({ error: e.message.slice(0, 400) })); process.exit(1); });
JS
mkdir -p "$WORK/out"
docker run --rm --network host -v "$WORK:/w" -v "$WORK/out:/out" -v "$MAILDIR:/mail:ro" -w /w \
  -e EMAIL="$EMAIL" -e PASSWORD="$PASSWORD" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" -e START="$START" \
  "$PLAYWRIGHT_IMAGE" sh -c 'npm i -s playwright@1.58.0 > /dev/null 2>&1; node ui.js' < /dev/null > "$WORK/ui.out" 2>&1
UI=$(tail -1 "$WORK/ui.out")
j() { jq -r "$1 // false" <<< "$UI" 2>/dev/null; }
check "sign-up opens the code page naming the address" true "$(j .page)"
check "code e-mail delivered, code in the subject" true "$(j .code)"
check "a wrong code is refused" true "$(j .wrong)"
check "the right code opens the dashboard without the reminder" 0 "$(jq -r '.banner // "x"' <<< "$UI" 2>/dev/null)"
check "welcome e-mail after confirmation" true "$(j .welcome)"
[ -n "$(j .error | grep -v '^false$')" ] && echo "  ui: $UI"
if [ -n "${SHOTS:-}" ]; then cp "$WORK"/out/*.png "$SHOTS"/ 2>/dev/null || true; fi

echo "== the e-mail itself"
FILE=$(find "$MAILDIR/new" "$MAILDIR/cur" -type f -name "$(j .codeFile)*" 2>/dev/null | head -1)
if [ -n "$FILE" ]; then
  python3 - "$FILE" > "$WORK/mail.json" <<'PY'
import email, json, sys
from email import policy
msg = email.message_from_binary_file(open(sys.argv[1], "rb"), policy=policy.default)
parts = {p.get_content_type(): p.get_content() for p in msg.walk() if not p.is_multipart()}
print(json.dumps({
    "type": msg.get_content_type(),
    "from": f'{msg["From"].addresses[0].display_name} <{msg["From"].addresses[0].addr_spec}>',
    "auto": str(msg["Auto-Submitted"]),
    "msgid": str(msg["Message-ID"]).endswith("@xosting.net>"),
    "plain": "daqiqa amal qiladi" in parts.get("text/plain", ""),
    "html": "letter-spacing:8px" in parts.get("text/html", ""),
}))
PY
  m() { jq -r "$1" "$WORK/mail.json"; }
  check "multipart: plain text + HTML" "multipart/alternative true true" "$(m .type) $(m .plain) $(m .html)"
  check "sender" "xosting.net <no-reply@xosting.net>" "$(m .from)"
  check "marked automatic, Message-ID on xosting.net" "auto-generated true" "$(m .auto) $(m .msgid)"
else
  bad "code e-mail file not found"
fi

echo "== the account"
USER_ID=$(sql auth_db "select id from accounts_user where email='$EMAIL'")
check "email_verified in the database" t "$(sql auth_db "select email_verified from accounts_user where id='$USER_ID'")"
check "the code is spent" "0" "$(sql auth_db "select count(*) from accounts_emailcode where user_id='$USER_ID' and used_at is null")"
curl -sS -o "$WORK/tok" -X POST "$API/api/v1/auth/token" -H 'Content-Type: application/json' \
  -d "$(jq -nc --arg e "$EMAIL" --arg p "$PASSWORD" '{email:$e,password:$p}')"
ACCESS=$(jq -r .access "$WORK/tok")
check "the free trial is offered now" "true ok" \
  "$(curl -sS "$API/api/v1/billing/subscriptions/trial" -H "Authorization: Bearer $ACCESS" | jq -r '"\(.eligible) \(.reason)"')"

echo
echo "passed: $PASS, failed: $FAIL"
[ "$FAIL" = 0 ]
