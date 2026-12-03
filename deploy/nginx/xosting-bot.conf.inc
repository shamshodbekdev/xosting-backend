# bot.xosting.net: free Telegram bot webhook manager (static site, deploy/bot-site).
# Included from xosting.conf. `deploy/xostingctl nginx` installs it only once the
# bot.xosting.net certificate exists (an empty placeholder before that).
#
# The page never sends the bot token here: the browser calls https://api.telegram.org
# directly, and the CSP below lets it connect nowhere else. This server only serves
# static files; it has no API, no proxy and no logging of request bodies.
server {
    listen __PUBLIC_IP__:443 ssl;
    http2 on;
    server_name bot.xosting.net;
    ssl_certificate     /etc/letsencrypt/live/bot.xosting.net/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bot.xosting.net/privkey.pem;
    include snippets/xosting-ssl.conf;

    root /var/www/bot-xosting;
    index index.html;
    disable_symlinks on;
    charset utf-8;
    charset_types text/css application/javascript text/plain;
    access_log /var/log/nginx/bot.xosting.net.access.log;
    error_log  /var/log/nginx/bot.xosting.net.error.log warn;

    limit_req zone=xosting_web burst=60 nodelay;
    limit_conn xosting_conn 50;
    limit_req_status 429;
    limit_conn_status 429;
    client_max_body_size 1k;

    gzip on;
    gzip_types text/css application/javascript text/plain image/svg+xml;
    gzip_min_length 512;
    gzip_vary on;

    # Every response, including errors. connect-src is the only network door: api.telegram.org.
    add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src https://api.telegram.org; font-src 'none'; object-src 'none'; media-src 'none'; frame-src 'none'; worker-src 'none'; manifest-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'; require-trusted-types-for 'script'; trusted-types 'none'; upgrade-insecure-requests" always;
    add_header Strict-Transport-Security "max-age=31536000" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "no-referrer" always;
    add_header Permissions-Policy "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), payment=(), usb=(), interest-cohort=(), browsing-topics=()" always;
    add_header Cross-Origin-Opener-Policy "same-origin" always;
    add_header Cross-Origin-Resource-Policy "same-origin" always;
    # Small files: always revalidate (ETag), so a deploy is visible at once.
    add_header Cache-Control "no-cache" always;

    if ($request_method !~ ^(GET|HEAD)$) { return 405; }

    location = / { try_files /index.html =404; }
    location ~ /\. { return 404; }
    location / { try_files $uri =404; }
}
