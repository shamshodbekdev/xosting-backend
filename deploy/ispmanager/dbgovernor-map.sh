#!/usr/bin/env bash
# Build /etc/container/dbuser-map for MySQL Governor on an ISPmanager host.
#
# Governor can only move an abusing MySQL user's queries into the hosting account's LVE
# when it knows which account (uid) that MySQL user belongs to. CloudLinux's map
# generator (mysqlgovernor.py --dbupdate) supports cPanel, DirectAdmin and Plesk only;
# with ISPmanager it writes nothing, so restrictions are logged but never throttle.
#
# Map format, one line per MySQL user:  <mysql user> <account> <uid>
# Every ISPmanager user is mapped to itself; every MySQL user with a grant on a database
# that ISPmanager says an account owns is mapped to that account. Service users
# (powerdns, roundcube, ispmgr, ...) own no ISPmanager database and stay unmapped.
#
# Run by xosting-dbgovernor-map.timer every 5 minutes; restarts db_governor only when the
# map changes. Usage: deploy/ispmanager/dbgovernor-map.sh [--dry-run]
set -Eeuo pipefail
MAP=/etc/container/dbuser-map
export HOME="${HOME:-/root}"   # mysql reads /root/.my.cnf (HOME is unset under systemd)
M=/usr/local/mgr5/sbin/mgrctl
tmp="$(mktemp "$MAP.XXXXXX")"; trap 'rm -f "$tmp"' EXIT

declare -A owner_of   # database -> ISPmanager account
while IFS= read -r line; do
  [[ "$line" == *" server=MySQL "* ]] || continue
  db="$(sed -n 's/.* name=\([^ ]*\) .*/\1/p' <<<"$line")"
  own="$(sed -n 's/.* owner=\([^ ]*\) .*/\1/p' <<<"$line")"
  [ -n "$db" ] && [ -n "$own" ] && owner_of["$db"]="$own"
done < <($M -m ispmgr db)

{
  # accounts map to themselves
  for acct in $($M -m ispmgr user | sed -n 's/.*\bname=\([^ ]*\).*/\1/p'); do
    uid="$(id -u "$acct" 2>/dev/null)" || continue
    echo "$acct $acct $uid"
  done
  # MySQL users -> account owning the database they are granted on (mysql.db escapes "_")
  mysql -NBre "SELECT DISTINCT user, db FROM mysql.db WHERE user NOT LIKE 'mysql.%'" |
  while read -r dbuser db; do
    db="${db//\\_/_}"; db="${db//\\%/%}"
    acct="${owner_of[$db]:-}"; [ -n "$acct" ] || continue
    uid="$(id -u "$acct" 2>/dev/null)" || continue
    echo "$dbuser $acct $uid"
  done
} | sort -u > "$tmp"

if [ "${1:-}" = "--dry-run" ]; then cat "$tmp"; exit 0; fi
if [ -f "$MAP" ] && cmp -s "$tmp" "$MAP"; then exit 0; fi
chmod 644 "$tmp"; mv "$tmp" "$MAP"; trap - EXIT
echo "dbuser-map updated: $(wc -l < "$MAP") entries"
systemctl is-active --quiet db_governor && systemctl restart db_governor
