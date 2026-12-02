#!/usr/bin/env bash
# Install the certbot deploy hook and the mail certificate sync (root, idempotent).
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
H=/etc/letsencrypt/renewal-hooks/deploy
install -m 755 xosting-mail-cert.sh /usr/local/sbin/xosting-mail-cert
install -m 755 xosting-panel-cert.sh /usr/local/sbin/xosting-panel-cert
install -m 755 xosting-deploy-hook.sh "$H/xosting-deploy-hook.sh"
rm -f "$H/install-exim-cert.sh" "$H/reload-nginx.sh"   # replaced by xosting-deploy-hook.sh
systemctl disable --now --quiet xosting-mail-cert-sync.timer 2>/dev/null || true   # old name
rm -f /etc/systemd/system/xosting-mail-cert-sync.{service,timer}
install -m 644 xosting-cert-sync.service xosting-cert-sync.timer /etc/systemd/system/
touch /var/log/xosting-cert-deploy.log && chmod 600 /var/log/xosting-cert-deploy.log
systemctl daemon-reload
systemctl enable --now --quiet certbot-renew.timer xosting-cert-sync.timer
/usr/local/sbin/xosting-mail-cert
/usr/local/sbin/xosting-panel-cert
echo "hooks: $(ls "$H")"
