#!/usr/bin/env bash
# Check every public TLS endpoint: chain and hostname verification, issuer, expiry.
# Usage: deploy/letsencrypt/check-tls.sh [ip]   (default 82.23.250.213; works from any host)
# Exit status 1 if any endpoint fails verification or expires within 10 days.
set -uo pipefail
IP="${1:-82.23.250.213}"
MAIL=isp.xosting.net
# name  port  openssl -starttls protocol ("-" = TLS from the first byte)
ENDPOINTS="
xosting.net 443 -
www.xosting.net 443 -
auth.xosting.net 443 -
my.xosting.net 443 -
admin.xosting.net 443 -
api.xosting.net 443 -
isp.xosting.net 1500 -
$MAIL 993 -
$MAIL 995 -
$MAIL 465 -
$MAIL 587 smtp
$MAIL 25 smtp
$MAIL 143 imap
$MAIL 110 pop3
"
bad=0
printf '%-18s %-5s %-6s %-22s %-8s %-11s %s\n' NAME PORT SNI VERIFY ISSUER EXPIRES DAYS
while read -r name port starttls; do
  [ -n "$name" ] || continue
  for sni in yes no; do
    # without SNI only the mail ports matter (mail clients may omit it); web needs SNI
    [ "$sni" = no ] && [ "$port" = 443 -o "$port" = 1500 ] && continue
    args=(-connect "$IP:$port" -verify_hostname "$name" -verify_return_error)
    [ "$sni" = yes ] && args+=(-servername "$name") || args+=(-noservername)
    [ "$starttls" != - ] && args+=(-starttls "$starttls")
    out=$(echo QUIT | timeout 15 openssl s_client "${args[@]}" 2>&1 | tr -d '\0')
    verify=$(grep -oE 'Verify return code: [0-9]+ \([^)]*\)' <<<"$out" | head -1 | sed 's/Verify return code: //')
    cert=$(openssl x509 -noout -issuer -enddate 2>/dev/null <<<"$out")
    issuer=$(sed -n 's/.*CN *= *\([^,]*\).*/\1/p' <<<"$(grep issuer <<<"$cert")")
    end=$(sed -n 's/notAfter=//p' <<<"$cert")
    days=$(( ( $(date -d "$end" +%s 2>/dev/null || echo 0) - $(date +%s) ) / 86400 ))
    [ "${verify%% *}" = 0 ] && [ "$days" -ge 10 ] || bad=1
    printf '%-18s %-5s %-6s %-22s %-8s %-11s %s\n' "$name" "$port" "$sni" "${verify:-no TLS}" \
      "${issuer:--}" "$(date -d "$end" +%F 2>/dev/null || echo -)" "$days"
  done
done <<<"$ENDPOINTS"
exit $bad
