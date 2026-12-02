#!/bin/sh
# Make the panel (ihttpd, :1500) serve the certificate ISPmanager last wrote for
# isp.xosting.net. ISPmanager's own Let's Encrypt (acme.sh, cron "acmesh.certs.update")
# renews /usr/local/mgr5/etc/ihttpd_lets.crt; ihttpd reads certificates only at start, so
# if the served certificate differs from the file, restart ihttpd (a few seconds of panel
# downtime, only after a renewal). Run daily by xosting-cert-sync.timer.
# Installed as /usr/local/sbin/xosting-panel-cert.
set -eu
NAME=isp.xosting.net
FILE=/usr/local/mgr5/etc/ihttpd_lets.crt
ADDR=82.23.250.213:1500
LOG=/var/log/xosting-cert-deploy.log
log() { printf '%s panel-cert: %s\n' "$(date -u +%FT%TZ)" "$*" >> "$LOG"; }
fp() { openssl x509 -noout -fingerprint -sha256 2>/dev/null; }

[ -s "$FILE" ] || { log "no $FILE (panel certificate not configured)"; exit 0; }
on_disk=$(fp < "$FILE")
served=$(echo | timeout 15 openssl s_client -connect "$ADDR" -servername "$NAME" 2>/dev/null | fp || true)
if [ -n "$served" ] && [ "$served" = "$on_disk" ]; then
  exit 0
fi
log "served certificate differs from $FILE (served: ${served:-none}); restarting ihttpd"
systemctl restart ihttpd
for _ in $(seq 60); do
  served=$(echo | timeout 5 openssl s_client -connect "$ADDR" -servername "$NAME" 2>/dev/null | fp || true)
  [ "$served" = "$on_disk" ] && { log "ihttpd restarted, now serving $(openssl x509 -noout -enddate < "$FILE")"; exit 0; }
  sleep 2
done
log "ERROR ihttpd still does not serve $FILE"
exit 1
