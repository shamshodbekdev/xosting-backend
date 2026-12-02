#!/usr/bin/env bash
# Install the xosting.net ISPmanager plugin (root, on the ISPmanager host; idempotent):
#   func=xosting.release_mysql  - kill an account's MySQL connections and lift its
#                                 MySQL Governor restriction (hosting-service calls it
#                                 before user.delete when terminating an account)
# Restarts the ISPmanager core process (a few seconds) only when a file changed.
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/plugin"
changed=0
install_if_changed() {  # src dest mode
  if ! cmp -s "$1" "$2"; then install -m "$3" -o root -g root "$1" "$2"; changed=1; fi
}
install_if_changed ispmgr_mod_xosting.xml /usr/local/mgr5/etc/xml/ispmgr_mod_xosting.xml 644
install_if_changed xosting_release_mysql /usr/local/mgr5/addon/xosting_release_mysql 750
touch /var/log/xosting-release-mysql.log && chmod 600 /var/log/xosting-release-mysql.log
if [ "$changed" = 1 ]; then
  /usr/local/mgr5/sbin/mgrctl -m ispmgr exit >/dev/null 2>&1 || true
  echo "plugin installed; ISPmanager core restarted"
else
  echo "plugin already up to date"
fi
