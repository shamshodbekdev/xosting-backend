#!/usr/bin/env bash
# Create (or refresh) the platform's own xosting.net zone on the local PowerDNS.
#   deploy/pdns/bootstrap-xosting-zone.sh
# The zone is NOT owned by the domain-service sync (account is empty), so the sync never
# touches it. It only becomes authoritative on the internet if the registrar delegates
# xosting.net to ns1-ns4.xosting.net (with glue records). Until then the registrar's DNS
# (Spaceship) stays authoritative and must carry the same ns1-ns4 A records.
set -Eeuo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
KEY="$(grep -E '^PDNS_API_KEY=' "$REPO_DIR/.env" | cut -d= -f2-)"
IP="$(grep -E '^PDNS_PUBLIC_IP=' "$REPO_DIR/.env" | cut -d= -f2-)"
API=http://127.0.0.1:8081/api/v1/servers/localhost
H=(-sS -f -H "X-API-Key: $KEY" -H 'Content-Type: application/json')

a() { printf '{"name":"%s","type":"A","ttl":3600,"changetype":"REPLACE","records":[{"content":"%s","disabled":false}]}' "$1" "$IP"; }
NS='["ns1.xosting.net.","ns2.xosting.net.","ns3.xosting.net.","ns4.xosting.net."]'

if ! curl "${H[@]}" "$API/zones/xosting.net." -o /dev/null 2>/dev/null; then
  curl "${H[@]}" -X POST "$API/zones" \
    -d "{\"name\":\"xosting.net.\",\"kind\":\"Native\",\"soa_edit_api\":\"DEFAULT\",\"nameservers\":$NS}" -o /dev/null
  echo "created zone xosting.net."
fi
rrsets=""
for n in xosting.net. www.xosting.net. auth.xosting.net. my.xosting.net. admin.xosting.net. \
         api.xosting.net. ns1.xosting.net. ns2.xosting.net. ns3.xosting.net. ns4.xosting.net.; do
  rrsets+="$(a "$n"),"
done
rrsets+='{"name":"xosting.net.","type":"CAA","ttl":3600,"changetype":"REPLACE","records":[{"content":"0 issue \"letsencrypt.org\"","disabled":false}]}'
curl "${H[@]}" -X PATCH "$API/zones/xosting.net." -d "{\"rrsets\":[${rrsets}]}" -o /dev/null
echo "xosting.net. records refreshed"
