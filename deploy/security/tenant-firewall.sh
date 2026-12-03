#!/bin/sh
# Hosting customers (ISPmanager users, all in the mgrsecure group) must not reach the
# platform's internal services from their sites, cron jobs or SSH: the Docker network,
# the platform's Redis/PostgreSQL/web ports on 127.0.0.1 and the PowerDNS API.
# Their own databases (MySQL 3306, PostgreSQL 5432), mail and the public sites stay open.
#
# Rules live in the raw table, which neither ISPmanager's firewall nor Docker rewrites.
# Idempotent; installed as xosting-tenant-firewall.service (runs after docker and iptables).
set -eu

CHAIN=XOSTING_TENANT
GROUP=mgrsecure
# 3000-3004 web apps, 5433 platform PostgreSQL, 6380 Redis, 8025 mailpit, 8081 PowerDNS API,
# 8088 API gateway (customers use the public https://api.xosting.net instead)
PORTS=3000:3004,5433,6380,8025,8081,8088
DOCKER_NETS="172.16.0.0/12"

for ipt in iptables ip6tables; do
  $ipt -w -t raw -N $CHAIN 2>/dev/null || true
  $ipt -w -t raw -F $CHAIN
  $ipt -w -t raw -C OUTPUT -j $CHAIN 2>/dev/null || $ipt -w -t raw -I OUTPUT 1 -j $CHAIN
  $ipt -w -t raw -A $CHAIN -p tcp -m multiport --dports $PORTS \
    -m owner --gid-owner $GROUP --suppl-groups -j DROP
done
for net in $DOCKER_NETS; do
  iptables -w -t raw -A $CHAIN -d "$net" -m owner --gid-owner $GROUP --suppl-groups -j DROP
done
echo "tenant firewall: $(iptables -w -t raw -S $CHAIN | grep -c DROP) ipv4 + $(ip6tables -w -t raw -S $CHAIN | grep -c DROP) ipv6 rules"
