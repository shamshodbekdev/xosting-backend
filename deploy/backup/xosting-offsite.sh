#!/usr/bin/env bash
# Copies the nightly backups off this server, encrypted on the server before upload
# (rclone crypt: file contents and names), to S3-compatible object storage.
#
#   deploy/backup/xosting-offsite.sh                 # upload + verify (xosting-offsite.timer)
#   deploy/backup/xosting-offsite.sh list [path]     # what is stored offsite (decrypted names)
#   deploy/backup/xosting-offsite.sh restore <path> <local-dir>
#                                                    # download + decrypt, e.g.
#                                                    #   restore platform/20261203T031500Z /root/restore
#
# Sources:  /var/backups/xosting -> platform/  (PostgreSQL, Redis, PowerDNS, config)
#           /var/backup          -> hosting/   (ISPmanager: customer sites, mail, databases)
# Settings and secrets: /etc/xosting-offsite/offsite.env (mode 600, see offsite.env.example).
# Without the CRYPT_* values nobody, including us, can read the copies: keep them off-server too.
set -euo pipefail
umask 077

ENV_FILE=${OFFSITE_ENV:-/etc/xosting-offsite/offsite.env}
STATE_DIR=${OFFSITE_STATE_DIR:-/var/lib/xosting-offsite}
SOURCES=("platform=${PLATFORM_DIR:-/var/backups/xosting}" "hosting=${HOSTING_DIR:-/var/backup}")

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

[[ -r $ENV_FILE ]] || die "$ENV_FILE not found (copy deploy/backup/offsite.env.example)"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
[[ -n ${CRYPT_PASSWORD:-} && -n ${CRYPT_SALT:-} ]] || die "CRYPT_PASSWORD / CRYPT_SALT are empty in $ENV_FILE"
RETENTION_DAYS=${OFFSITE_RETENTION_DAYS:-30}

# rclone is configured from the environment only: no config file with secrets on disk
export RCLONE_CONFIG=/dev/null
if [[ -n ${OFFSITE_LOCAL_DIR:-} ]]; then
  # tests: a local directory stands in for the bucket
  export RCLONE_CONFIG_OFFSITE_TYPE=local
  BASE="offsite:$OFFSITE_LOCAL_DIR"
else
  if [[ -z ${S3_BUCKET:-} || -z ${S3_ACCESS_KEY_ID:-} || -z ${S3_SECRET_ACCESS_KEY:-} ]]; then
    # not set up yet: the nightly timer skips quietly (the alert bot reports it as a
    # warning); list / restore cannot work without a bucket
    [[ ${1:-upload} == upload ]] || die "S3_BUCKET / S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY are empty in $ENV_FILE"
    log "S3 is not configured in $ENV_FILE yet, nothing copied"
    exit 0
  fi
  export RCLONE_CONFIG_OFFSITE_TYPE=s3
  export RCLONE_CONFIG_OFFSITE_PROVIDER=${S3_PROVIDER:-Other}
  export RCLONE_CONFIG_OFFSITE_ENDPOINT=${S3_ENDPOINT:-}
  export RCLONE_CONFIG_OFFSITE_REGION=${S3_REGION:-auto}
  export RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID=$S3_ACCESS_KEY_ID
  export RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY=$S3_SECRET_ACCESS_KEY
  export RCLONE_CONFIG_OFFSITE_NO_CHECK_BUCKET=true  # keys may be limited to one bucket
  BASE="offsite:$S3_BUCKET/${S3_PREFIX:-xosting}"
fi
export RCLONE_CONFIG_OFFSITECRYPT_TYPE=crypt
export RCLONE_CONFIG_OFFSITECRYPT_REMOTE=$BASE
RCLONE_CONFIG_OFFSITECRYPT_PASSWORD=$(printf '%s' "$CRYPT_PASSWORD" | rclone obscure -)
RCLONE_CONFIG_OFFSITECRYPT_PASSWORD2=$(printf '%s' "$CRYPT_SALT" | rclone obscure -)
export RCLONE_CONFIG_OFFSITECRYPT_PASSWORD RCLONE_CONFIG_OFFSITECRYPT_PASSWORD2
RC=(rclone --retries 5 --low-level-retries 10 --log-level NOTICE)

case ${1:-upload} in
  list)
    exec "${RC[@]}" lsf -R --format tsp "offsitecrypt:${2:-}"
    ;;
  restore)
    [[ $# -eq 3 ]] || die "usage: $0 restore <offsite path> <local dir>"
    mkdir -p "$3"
    "${RC[@]}" copy --stats-one-line --stats 30s "offsitecrypt:$2" "$3"
    log "restored offsitecrypt:$2 -> $3"
    exit 0
    ;;
  upload) ;;
  *) die "unknown command: $1 (upload | list | restore)" ;;
esac

mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/lock"
flock -n 9 || die "another offsite run is in progress"

started=$(date +%s)
total=0
for entry in "${SOURCES[@]}"; do
  name=${entry%%=*} dir=${entry#*=}
  [[ -d $dir ]] || die "source $dir is missing"
  log "upload $dir -> $name/"
  "${RC[@]}" mkdir "offsitecrypt:$name"
  "${RC[@]}" copy --transfers 4 --stats-one-line --stats 60s "$dir" "offsitecrypt:$name"
  # every local file must be present offsite with the same content (compares the
  # encrypted checksum, nothing is downloaded)
  "${RC[@]}" cryptcheck --one-way "$dir" "offsitecrypt:$name"
  # offsite keeps longer than the server (14 / 7 days); older copies are pruned
  "${RC[@]}" delete --min-age "${RETENTION_DAYS}d" "offsitecrypt:$name"
  "${RC[@]}" rmdirs --leave-root "offsitecrypt:$name" || true
  size=$(du -sb "$dir" | cut -f1)
  total=$((total + size))
done

printf '{"finished": %s, "started": %s, "bytes": %s}\n' "$(date +%s)" "$started" "$total" \
  >"$STATE_DIR/last-success.json"
log "offsite copy OK: $((total / 1024 / 1024)) MiB verified in $(($(date +%s) - started)) s"
