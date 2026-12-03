#!/usr/bin/env bash
# Unit + flow tests of services/webhook-bot against a throwaway PostgreSQL database.
#   deploy/tests/webhook-bot-tests.sh [pytest args]
# Builds the test image (ruff runs during the build), creates database webhook_bot_test with
# a random password in the compose postgres, runs pytest on the compose network, drops it.
# Also checks that app/site_texts.json matches the website's i18n.js.
set -Eeuo pipefail
cd "$(dirname "$0")/../.."
DC=(deploy/xostingctl compose)
NET="${NET:-xosting_backend}"
PGU="$(sed -n 's/^POSTGRES_USER=//p' .env | tail -n1)"; PGU="${PGU:-postgres}"

echo "== site texts in sync with deploy/bot-site"
diff <(node services/webhook-bot/scripts/export_site_texts.mjs) services/webhook-bot/app/site_texts.json \
  && echo "ok" || { echo "site_texts.json is stale: run the export script" >&2; exit 1; }

echo "== build test image (ruff check + format)"
docker build -q -f infrastructure/docker/webhook-bot.Dockerfile --target test -t xosting-webhook-bot:test . >/dev/null

PW="$(openssl rand -hex 16)"
psql_() { "${DC[@]}" exec -T postgres psql -v ON_ERROR_STOP=1 -q -U "$PGU" -d postgres "$@"; }
cleanup() { psql_ -c "DROP DATABASE IF EXISTS webhook_bot_test" -c "DROP ROLE IF EXISTS webhook_bot_test" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cleanup
psql_ -c "CREATE ROLE webhook_bot_test LOGIN PASSWORD '$PW'" -c "CREATE DATABASE webhook_bot_test OWNER webhook_bot_test" >/dev/null

echo "== pytest"
docker run --rm --network "$NET" \
  -e TEST_DATABASE_URL="postgresql://webhook_bot_test:$PW@postgres:5432/webhook_bot_test" \
  -v "$PWD/deploy/bot-site:/deploy/bot-site:ro" \
  xosting-webhook-bot:test pytest -q -p no:cacheprovider "$@"
