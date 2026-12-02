#!/bin/sh
# certbot deploy hook: give Exim the isp.xosting.net certificate, so SMTP clients that
# connect with SNI isp.xosting.net (notification-service: SMTP_HOST=isp.xosting.net,
# STARTTLS on 587) see a valid certificate. Exim selects /etc/exim/ssl/<SNI>.crt|.key.
# Installed as /etc/letsencrypt/renewal-hooks/deploy/install-exim-cert.sh.
set -eu
NAME=isp.xosting.net
case " ${RENEWED_DOMAINS:-$NAME} " in *" $NAME "*) ;; *) exit 0 ;; esac
LIVE=/etc/letsencrypt/live/$NAME
install -m 644 -o root -g exim "$LIVE/fullchain.pem" "/etc/exim/ssl/$NAME.crt"
install -m 640 -o root -g exim "$LIVE/privkey.pem" "/etc/exim/ssl/$NAME.key"
systemctl reload exim 2>/dev/null || systemctl restart exim
