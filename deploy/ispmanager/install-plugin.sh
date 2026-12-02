#!/usr/bin/env bash
# Install the xosting.net ISPmanager plugin (root, on the ISPmanager host; idempotent):
#   func=xosting.release_mysql  - kill an account's MySQL connections and lift its
#                                 MySQL Governor restriction (hosting-service calls it
#                                 before user.delete when terminating an account)
#   func=xosting.apply_limits   - apply the plan's inode limit to a new account
#                                 (hosting-service calls it after user.edit)
# and xosting-inode-limits.timer (re-applies every account's inode limit every 15 minutes).
# Restarts the ISPmanager core process (a few seconds) only when a file changed.
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/plugin"
changed=0
install_if_changed() {  # src dest mode
  if ! cmp -s "$1" "$2"; then install -m "$3" -o root -g root "$1" "$2"; changed=1; fi
}
install_if_changed ispmgr_mod_xosting.xml /usr/local/mgr5/etc/xml/ispmgr_mod_xosting.xml 644
install_if_changed xosting_release_mysql /usr/local/mgr5/addon/xosting_release_mysql 750
install_if_changed xosting_apply_limits /usr/local/mgr5/addon/xosting_apply_limits 750
for log in /var/log/xosting-release-mysql.log /var/log/xosting-inode-limits.log; do
  touch "$log" && chmod 600 "$log"
done
units=0
for unit in xosting-inode-limits.service xosting-inode-limits.timer; do
  if ! cmp -s "$unit" "/etc/systemd/system/$unit"; then
    install -m 644 "$unit" "/etc/systemd/system/$unit"; units=1
  fi
done
[ "$units" = 1 ] && systemctl daemon-reload
systemctl enable --now xosting-inode-limits.timer >/dev/null 2>&1
if [ "$changed" = 1 ]; then
  /usr/local/mgr5/sbin/mgrctl -m ispmgr exit >/dev/null 2>&1 || true
  echo "plugin installed; ISPmanager core restarted"
else
  echo "plugin already up to date"
fi
