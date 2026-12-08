#!/usr/bin/env bash
# Is xosting.net mail trusted by Gmail/Yandex/Mail.ru? Checks the public DNS (1.1.1.1 and
# 8.8.8.8) for the records the platform's e-mails need and prints what is missing.
#   SPF   TXT  xosting.net               v=spf1 ... ip4:<server> ...
#   DKIM  TXT  dkim._domainkey.xosting.net  the public key of /etc/exim/ssl/xosting.net.private
#   DMARC TXT  _dmarc.xosting.net         v=DMARC1; ...
#   MX         xosting.net               isp.xosting.net (bounces and replies come back)
#   PTR        <server ip>               isp.xosting.net (set at the hosting provider)
set -uo pipefail
DOMAIN="${DOMAIN:-xosting.net}"
IP="${IP:-82.23.250.213}"
HOST="${HOST:-isp.xosting.net}"
KEY="${KEY:-/etc/exim/ssl/$DOMAIN.private}"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  \033[32mOK  \033[0m %s\n' "$*"; }
bad() { FAIL=$((FAIL + 1)); printf '  \033[31mMISS\033[0m %s\n' "$*"; }
q() { dig +short "$@" @1.1.1.1; dig +short "$@" @8.8.8.8; }
txt() { q TXT "$1" | tr -d '"' | sed 's/" "//g' | sort -u; }

spf=$(txt "$DOMAIN" | grep -i '^v=spf1' | head -1)
if [ -n "$spf" ] && grep -qE "ip4:$IP([ /]|$)|(^| )a( |$)|(^| )mx( |$)" <<< "$spf"; then ok "SPF: $spf"; else bad "SPF on $DOMAIN (now: ${spf:-none})"; fi

want=$(openssl rsa -in "$KEY" -pubout -outform DER 2>/dev/null | base64 -w0)
dkim_ok=0; dkim_seen=""
for ns in 1.1.1.1 8.8.8.8; do  # each resolver on its own; a long TXT comes in 255-byte strings
  got=$(dig +short TXT "dkim._domainkey.$DOMAIN" @"$ns" | head -1 | tr -d '" ' | grep -o 'p=[A-Za-z0-9+/=]*' | cut -d= -f2-)
  dkim_seen="$dkim_seen${got:+$ns }"
  [ -n "$want" ] && [ "$got" = "$want" ] && dkim_ok=$((dkim_ok + 1))
done
if [ "$dkim_ok" = 2 ]; then ok "DKIM: key matches the server's (both resolvers)"
else bad "DKIM on dkim._domainkey.$DOMAIN (matching on $dkim_ok of 2 resolvers; answered: ${dkim_seen:-none})"; fi

dmarc=$(txt "_dmarc.$DOMAIN" | grep -i '^v=DMARC1' | head -1)
[ -n "$dmarc" ] && ok "DMARC: $dmarc" || bad "DMARC on _dmarc.$DOMAIN"

mx=$(q MX "$DOMAIN" | awk '{print $2}' | sed 's/\.$//' | sort -u | tr '\n' ' ')
grep -qw "$HOST" <<< "$mx" && ok "MX: $mx" || bad "MX of $DOMAIN -> $HOST (now: ${mx:-none})"

ptr=$(q -x "$IP" | sed 's/\.$//' | sort -u | head -1)
[ "$ptr" = "$HOST" ] && ok "PTR: $IP -> $ptr" || bad "PTR of $IP -> $HOST (now: ${ptr:-none}; set at the server provider)"

fwd=$(q A "$HOST" | sort -u | head -1)
[ "$fwd" = "$IP" ] && ok "A: $HOST -> $fwd" || bad "A of $HOST -> $IP (now: ${fwd:-none})"

echo
echo "ok: $PASS, missing: $FAIL"
[ "$FAIL" = 0 ]
