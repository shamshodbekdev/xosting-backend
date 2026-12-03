#!/usr/bin/env bash
# Create or update the ISPmanager presets (hosting plans) with their CloudLinux LVE limits.
#   deploy/ispmanager/presets.sh          (root, on the ISPmanager host; idempotent)
#
# ISPmanager applies the limit_cl_* values to each user's LVE when the user is created
# from a preset (check: lvectl list). Billing plan codes map to these preset names through
# HOSTING_PLAN_PRESETS in .env; express is the internal staff plan and is not sold.
#
# Plans come from deploy/ispmanager/plans.tsv (columns documented there). Inode limits are
# not an ISPmanager preset field: deploy/ispmanager/inode-limits.sh applies them per account.
set -euo pipefail
M=/usr/local/mgr5/sbin/mgrctl
existing=" $($M -m ispmgr preset | sed -n 's/.*name=\([^ ]*\).*/\1/p' | tr '\n' ' ') "
u() { [ "$1" = "-" ] && echo "" || echo "$1"; }
# DNS zones: one more than sites. Every account gets a free <name>.xosting.net address as an
# alias of its main site (hosting-service), and ISPmanager counts the alias as its own zone.
plus1() { [ "$1" = "-" ] && echo "" || echo $(($1 + 1)); }
PLANS="$(dirname "${BASH_SOURCE[0]}")/plans.tsv"
while read -r name sites mails dbs ftp cron cpu pmem io nproc ep backup disk _inodes; do
  [ -z "$name" ] || [ "${name#\#}" != "$name" ] && continue
  elid=(); [[ "$existing" == *" $name "* ]] && elid=(elid="$name")
  $M -m ispmgr preset.edit sok=ok "${elid[@]}" name="$name" \
    limit_webdomains="$(u "$sites")" limit_domains="$(plus1 "$sites")" limit_emaildomains="$(u "$sites")" \
    limit_emails="$(u "$mails")" limit_db="$(u "$dbs")" limit_db_users="$(u "$dbs")" \
    limit_ftp_users="$(u "$ftp")" limit_scheduler="$(u "$cron")" \
    limit_quota="$( [ "$disk" = - ] && echo "" || echo $((disk * 1024)) )" \
    limit_cl_cpu="$cpu" limit_cl_pmem="$pmem" limit_cl_io="$io" limit_cl_nproc="$nproc" \
    limit_cl_maxentryprocs="$ep" limit_cl_cagefs=on \
    limit_ssl=on limit_cgi=on limit_shell=on limit_git=on limit_phpcomposer=on \
    limit_php_mode_lsapi=on limit_php_mode_fcgi_nginxfpm=on limit_php_mode=php_mode_lsapi \
    limit_php_lsapi_version=8.4 limit_nodejs=on limit_nodejs_version=22.23.5 \
    limit_python=on limit_python_version=3.12 \
    backup="$backup" comment="xosting.net plan: $name" >/dev/null
  echo "preset $name: ok"
  # ISPmanager applies a preset only when a user is created: bring existing users of this
  # plan to all of its limits as well (disk, sites, mail, databases, LVE), the same way
  # hosting-service moves an account to another plan (ISPManagerClient.change_preset)
  for user in $($M -m ispmgr user | sed -n "s/.* name=\([^ ]*\) .*preset=$name\b.*/\1/p; s/^name=\([^ ]*\) .*preset=$name\b.*/\1/p" | sort -u); do
    $M -m ispmgr user.edit sok=ok elid="$user" preset="$name" \
      limit_webdomains="$(u "$sites")" limit_domains="$(plus1 "$sites")" limit_emaildomains="$(u "$sites")" \
      limit_emails="$(u "$mails")" limit_db="$(u "$dbs")" limit_db_users="$(u "$dbs")" \
      limit_ftp_users="$(u "$ftp")" limit_scheduler="$(u "$cron")" \
      limit_quota="$( [ "$disk" = - ] && echo "" || echo $((disk * 1024)) )" \
      limit_cl_cpu="$cpu" limit_cl_pmem="$pmem" limit_cl_io="$io" limit_cl_nproc="$nproc" \
      limit_cl_maxentryprocs="$ep" >/dev/null
    echo "  user $user: limits updated"
  done
done < "$PLANS"
