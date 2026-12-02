#!/usr/bin/env bash
# Install or update the alert bot (root, idempotent). Never overwrites alert.conf or
# secret.env. Usage: deploy/alert-bot/install.sh
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
[ -f /etc/xosting-alert/secret.env ] || { echo "missing /etc/xosting-alert/secret.env (BOT_TOKEN=...)" >&2; exit 1; }
install -d -m 700 /etc/xosting-alert /var/lib/xosting-alert /var/log/xosting-alert
chmod 600 /etc/xosting-alert/secret.env
[ -f /etc/xosting-alert/alert.conf ] || install -m 600 alert.conf.example /etc/xosting-alert/alert.conf
install -d -m 755 /opt/xosting-alert /opt/xosting-alert/xosting_alert
install -m 644 xosting_alert/*.py /opt/xosting-alert/xosting_alert/
install -m 755 run.py /opt/xosting-alert/run.py
find /opt/xosting-alert -name __pycache__ -prune -exec rm -rf {} +
install -m 644 xosting-alert.service /etc/systemd/system/xosting-alert.service
systemctl daemon-reload
systemctl enable --quiet xosting-alert.service
systemctl restart xosting-alert.service
sleep 3
systemctl is-active xosting-alert.service
