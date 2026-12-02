#!/bin/sh
# Serve the Let's Encrypt isp.xosting.net certificate on every mail port.
#
# ISPmanager points Dovecot (993, 995, 143, 110: ssl_cert/ssl_key) and Exim's default
# certificate (465, 587, 25 for clients without a matching SNI file) at
# /etc/exim/ssl/exim.{crt,key}, a self-signed pair it created at install. This script
# puts the certbot certificate into those files (and into Exim's SNI pair
# isp.xosting.net.{crt,key}), so no ISPmanager configuration is edited.
#
# Run by the certbot deploy hook (with --reload) and daily by
# xosting-cert-sync.timer (reloads only if a file differed, e.g. if ISPmanager
# ever rewrote exim.crt). Installed as /usr/local/sbin/xosting-mail-cert.
set -eu
NAME=isp.xosting.net
LIVE=/etc/letsencrypt/live/$NAME
SSL=/etc/exim/ssl
LOG=/var/log/xosting-cert-deploy.log
force=no; [ "${1:-}" = "--reload" ] && force=yes
log() { printf '%s mail-cert: %s\n' "$(date -u +%FT%TZ)" "$*" >> "$LOG"; }
fail() { log "ERROR $*"; echo "xosting-mail-cert: $*" >&2; exit 1; }

[ -s "$LIVE/fullchain.pem" ] && [ -s "$LIVE/privkey.pem" ] || fail "missing $LIVE"
# a key that does not match its certificate would break every TLS handshake
[ "$(openssl x509 -in "$LIVE/fullchain.pem" -noout -pubkey | sha256sum)" = \
  "$(openssl pkey -in "$LIVE/privkey.pem" -pubout | sha256sum)" ] || fail "key does not match certificate"

# keep ISPmanager's self-signed originals (once)
if [ ! -e "$SSL/exim.crt.ispmanager-orig" ] && ! cmp -s "$LIVE/fullchain.pem" "$SSL/exim.crt"; then
  cp -p "$SSL/exim.crt" "$SSL/exim.crt.ispmanager-orig"
  cp -p "$SSL/exim.key" "$SSL/exim.key.ispmanager-orig"
fi

changed=no
put() {  # src dst mode owner   (atomic, only when different)
  if ! cmp -s "$1" "$2"; then
    install -m "$3" -o "$4" -g exim "$1" "$2.new" && mv -f "$2.new" "$2"
    changed=yes
  fi
}
put "$LIVE/fullchain.pem" "$SSL/exim.crt" 444 exim
put "$LIVE/privkey.pem" "$SSL/exim.key" 400 exim
put "$LIVE/fullchain.pem" "$SSL/$NAME.crt" 644 root
put "$LIVE/privkey.pem" "$SSL/$NAME.key" 640 root

if [ "$changed" = yes ] || [ "$force" = yes ]; then
  systemctl reload exim 2>/dev/null || systemctl restart exim
  systemctl reload dovecot 2>/dev/null || systemctl restart dovecot
  log "$(openssl x509 -in "$SSL/exim.crt" -noout -enddate) installed=$changed; exim and dovecot reloaded"
fi
