#!/usr/bin/env bash
# Apply each hosting account's inode (file count) limit from its ISPmanager preset.
#   deploy/ispmanager/inode-limits.sh            every panel user with a preset from plans.tsv
#   deploy/ispmanager/inode-limits.sh <user>...  only these users
#   --dry-run                                    print what would change, change nothing
#   --clear <user>                               remove the user's limit (before user.delete)
#
# ISPmanager enforces disk space itself (preset limit_quota -> XFS group quota) but has no
# inode limit worth the name (it derives a huge one from the disk size), so the per-plan
# file limit is a CloudLinux user quota set here with cl-quota (soft = hard). cl-quota
# limits survive ISPmanager's user.edit, suspend and resume.
#
# Called by the plugin function xosting.apply_limits (hosting-service): right after
# provisioning, and with --clear right before terminating, because ISPmanager's user.delete
# leaves a user quota behind and the next account given that UID would inherit it.
# Every 15 minutes xosting-inode-limits.timer repairs drift and clears limits left on UIDs
# that no longer have a user (accounts deleted in the panel by hand).
# Never touches system accounts or UID 1000 (almalinux: owns the Docker data).
set -euo pipefail
M=/usr/local/mgr5/sbin/mgrctl
PLANS="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/plans.tsv"
DAT=/etc/container/cl-quotas.dat
DRY=0
[ "${1:-}" = "--dry-run" ] && { DRY=1; shift; }
if [ "${1:-}" = "--clear" ]; then
  u="${2:?--clear needs a user}"; uid=$(id -u "$u")
  [ "$uid" -gt 1000 ] || { echo "$u: uid $uid is protected" >&2; exit 1; }
  cl-quota -u "$u" -S default -H default >/dev/null    # also drops cl-quota's own record
  echo "$u: inode limit cleared"
  exit 0
fi

declare -A INODES
while read -r name _ _ _ _ _ _ _ _ _ _ _ _ inodes; do
  [ -z "$name" ] || [ "${name#\#}" != "$name" ] && continue
  INODES[$name]=$inodes
done < "$PLANS"

# user -> preset, from the panel (one call)
declare -A PRESET
while read -r line; do
  u=$(sed -n 's/.*\bname=\([^ ]*\).*/\1/p' <<<"$line"); p=$(sed -n 's/.*\bpreset=\([^ ]*\).*/\1/p' <<<"$line")
  [ -n "$u" ] && PRESET[$u]=$p
done < <($M -m ispmgr user)

users=("$@")
[ ${#users[@]} -gt 0 ] || users=("${!PRESET[@]}")
rc=0
for u in "${users[@]}"; do
  p=${PRESET[$u]:-}
  if [ -z "$p" ]; then echo "$u: not a panel user" >&2; rc=1; continue; fi
  limit=${INODES[$p]:-}
  [ -n "$limit" ] || continue                       # custom preset: not ours to manage
  uid=$(id -u "$u" 2>/dev/null) || { echo "$u: no system user" >&2; rc=1; continue; }
  [ "$uid" -gt 1000 ] || { echo "$u: uid $uid is protected, skipped" >&2; continue; }
  [ "$limit" = - ] && want=0 || want=$limit         # 0 = no limit in the quota report
  have=$(xfs_quota -x -c "report -u -i -n -N" / | awk -v id="#$uid" '$1==id {print $4; exit}')
  [ "${have:-0}" = "$want" ] && continue
  if [ "$DRY" = 1 ]; then echo "$u ($p): inodes ${have:-0} -> $want (dry run)"; continue; fi
  if [ "$want" = 0 ]; then cl-quota -u "$u" -S unlimited -H unlimited >/dev/null
  else cl-quota -u "$u" -S "$want" -H "$want" >/dev/null; fi
  echo "$u ($p): inodes ${have:-0} -> $want"
done

# Limits left on UIDs without a user (cl-quota refuses those, so clear XFS and its record).
if [ $# -eq 0 ]; then
  for uid in $( { xfs_quota -x -c "report -u -i -n -N" / | awk '$1 ~ /^#[0-9]+$/ && ($3 > 0 || $4 > 0) {print substr($1, 2)}'
                  [ -f "$DAT" ] && awk -F' = ' '$1 ~ /^[0-9]+$/ {print $1}' "$DAT"; } | sort -un); do
    [ "$uid" -gt 1000 ] || continue
    getent passwd "$uid" >/dev/null && continue
    if [ "$DRY" = 1 ]; then echo "uid $uid: orphaned inode limit would be cleared"; continue; fi
    xfs_quota -x -c "limit -u isoft=0 ihard=0 $uid" /
    [ -f "$DAT" ] && ( flock 9; sed -i "/^$uid = /d" "$DAT" ) 9>"$DAT.lock"
    echo "uid $uid: orphaned inode limit cleared"
  done
fi
exit $rc
