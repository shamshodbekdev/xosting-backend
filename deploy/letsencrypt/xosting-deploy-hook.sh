#!/bin/sh
# certbot deploy hook, run once for every renewed certificate (RENEWED_LINEAGE).
# Installed as /etc/letsencrypt/renewal-hooks/deploy/xosting-deploy-hook.sh.
#   * every certificate: nginx -t, then reload nginx (all platform domains are served by it)
#   * isp.xosting.net:   install it for Exim and Dovecot and reload both
# The panel (ihttpd, port 1500) does not use certbot: ISPmanager's own Let's Encrypt
# (acme.sh, cron "acmesh.certs.update") renews its certificate and restarts ihttpd.
set -u
LOG=/var/log/xosting-cert-deploy.log
name=$(basename "${RENEWED_LINEAGE:-unknown}")
log() { printf '%s deploy-hook[%s]: %s\n' "$(date -u +%FT%TZ)" "$name" "$*" >> "$LOG"; }
log "renewed: ${RENEWED_DOMAINS:-?}"
rc=0
if nginx -t -q 2>>"$LOG"; then
  systemctl reload nginx && log "nginx reloaded" || { log "nginx reload FAILED"; rc=1; }
else
  log "nginx -t FAILED, nginx not reloaded"; rc=1
fi
if [ "$name" = isp.xosting.net ]; then
  /usr/local/sbin/xosting-mail-cert --reload && log "mail certificate installed" || rc=1
fi
exit $rc
