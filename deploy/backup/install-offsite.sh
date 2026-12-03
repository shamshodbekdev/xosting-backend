#!/usr/bin/env bash
# Installs the offsite copy (root, idempotent). Creates /etc/xosting-offsite/offsite.env with
# fresh encryption keys the first time; never overwrites it.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
command -v rclone >/dev/null || dnf -y -q install rclone
install -d -m 700 /etc/xosting-offsite /var/lib/xosting-offsite
env=/etc/xosting-offsite/offsite.env
if [[ ! -f $env ]]; then
  umask 077
  sed -e "s|^CRYPT_PASSWORD=$|CRYPT_PASSWORD=$(openssl rand -base64 33 | tr -d '/+=\n')|" \
      -e "s|^CRYPT_SALT=$|CRYPT_SALT=$(openssl rand -base64 33 | tr -d '/+=\n')|" \
      "$here/offsite.env.example" >"$env"
  chmod 600 "$env"
  echo "created $env with new encryption keys: add the S3 values and copy the keys off the server"
fi
install -m 644 "$here/../systemd/xosting-offsite.service" "$here/../systemd/xosting-offsite.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now xosting-offsite.timer
systemctl list-timers xosting-offsite.timer --no-pager | head -2
