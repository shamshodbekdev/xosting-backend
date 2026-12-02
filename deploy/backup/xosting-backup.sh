#!/usr/bin/env bash
# Nightly backup of the xosting.net single-host deployment.
#
#   deploy/backup/xosting-backup.sh            # run by xosting-backup.timer
#   BACKUP_ROOT=/mnt/x RETENTION_DAYS=30 deploy/backup/xosting-backup.sh
#
# Produces $BACKUP_ROOT/<UTC timestamp>/ with:
#   postgres-all.sql.gz       pg_dumpall (roles + every database)
#   <db>.dump                 pg_dump -Fc per database (selective restore with pg_restore)
#   redis.rdb                 Redis snapshot (streams, Celery queues)
#   pdns.sqlite3              PowerDNS zones (online SQLite backup; pdns container), or
#   pdns-mysql.sql.gz         ISPmanager's PowerDNS database (XOSTING_ISPMANAGER=1 hosts)
#   config.tar.gz             .env, nginx, Let's Encrypt, PowerDNS and fail2ban config
#   SHA256SUMS
# and deletes backup directories older than RETENTION_DAYS.
set -Eeuo pipefail
umask 077

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/xosting}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="$BACKUP_ROOT/$STAMP"
COMPOSE=(docker compose -f "$REPO_DIR/infrastructure/docker-compose.yml"
         -f "$REPO_DIR/infrastructure/docker-compose.prod.yml")
ISPMANAGER=0
if grep -qx 'XOSTING_ISPMANAGER=1' "$REPO_DIR/.env"; then
  ISPMANAGER=1
  COMPOSE+=(-f "$REPO_DIR/infrastructure/docker-compose.ispmanager.yml")
fi
COMPOSE+=(--env-file "$REPO_DIR/.env")

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
fail() { log "BACKUP FAILED: $*"; rm -rf "$DEST.partial"; exit 1; }
trap 'fail "line $LINENO: $BASH_COMMAND"' ERR

mkdir -p "$DEST.partial"
cd "$DEST.partial"

pg_user="$(grep -E '^POSTGRES_USER=' "$REPO_DIR/.env" | cut -d= -f2-)"
pg_user="${pg_user:-postgres}"

log "postgres: pg_dumpall"
"${COMPOSE[@]}" exec -T postgres pg_dumpall -U "$pg_user" | gzip -6 > postgres-all.sql.gz
gzip -t postgres-all.sql.gz

for db in $("${COMPOSE[@]}" exec -T postgres psql -U "$pg_user" -At -c \
    "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"); do
  log "postgres: pg_dump $db"
  "${COMPOSE[@]}" exec -T postgres pg_dump -U "$pg_user" -Fc "$db" > "$db.dump"
  [ -s "$db.dump" ] || fail "empty dump for $db"
done

log "redis: snapshot"
"${COMPOSE[@]}" exec -T redis redis-cli --rdb /tmp/backup.rdb > /dev/null
docker cp "$("${COMPOSE[@]}" ps -q redis):/tmp/backup.rdb" redis.rdb
"${COMPOSE[@]}" exec -T redis rm -f /tmp/backup.rdb

if [ "$ISPMANAGER" = 1 ]; then
  # ISPmanager's PowerDNS keeps every zone (its own and pdns-sync's) in MySQL.
  log "pdns: mysqldump powerdns (ISPmanager)"
  # Connect with PowerDNS's own credentials (gmysql-* in /etc/pdns/pdns.conf).
  pdns_conf_value() { sed -n "s/^$1=//p" /etc/pdns/pdns.conf | tail -n1; }
  printf '[client]\nuser=%s\npassword=%s\nhost=%s\nport=%s\n' \
    "$(pdns_conf_value gmysql-user)" "$(pdns_conf_value gmysql-password)" \
    "$(pdns_conf_value gmysql-host)" "$(pdns_conf_value gmysql-port)" > .pdns-my.cnf
  mysqldump --defaults-extra-file=.pdns-my.cnf --single-transaction --quick --no-tablespaces \
    "$(pdns_conf_value gmysql-dbname)" | gzip -6 > pdns-mysql.sql.gz
  rm -f .pdns-my.cnf
  gzip -t pdns-mysql.sql.gz
else
  log "pdns: sqlite online backup"
  "${COMPOSE[@]}" exec -T pdns python3 -c \
    "import sqlite3; s=sqlite3.connect('/var/lib/powerdns/pdns.sqlite3'); d=sqlite3.connect('/tmp/pdns-backup.sqlite3'); s.backup(d); d.close(); s.close()"
  docker cp "$("${COMPOSE[@]}" ps -q pdns):/tmp/pdns-backup.sqlite3" pdns.sqlite3
  "${COMPOSE[@]}" exec -T pdns rm -f /tmp/pdns-backup.sqlite3
fi

log "config: archive"
tar -czf config.tar.gz --absolute-names --ignore-failed-read \
  "$REPO_DIR/.env" /etc/nginx/nginx.conf /etc/nginx/conf.d /etc/nginx/snippets \
  /etc/letsencrypt /etc/fail2ban/jail.local /etc/fail2ban/jail.d /etc/ssh/sshd_config.d \
  /etc/pdns /etc/container/mysql-governor.xml /etc/systemd/system/xosting.service /etc/systemd/system/xosting-backup.service \
  /etc/systemd/system/xosting-backup.timer 2>/dev/null

chmod 600 -- *
sha256sum -- * > SHA256SUMS
cd "$BACKUP_ROOT"
mv "$DEST.partial" "$DEST"
log "backup complete: $DEST ($(du -sh "$DEST" | cut -f1))"

find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime +"$RETENTION_DAYS" \
  -print -exec rm -rf {} + | sed 's/^/pruned: /'
