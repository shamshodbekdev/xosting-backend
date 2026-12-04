# docs.xosting.net: customer guides (static site built from the docs-xosting.net repository,
# published to /var/www/docs-xosting by its deploy.sh). doc.xosting.net redirects here.
# Included from xosting.conf. `deploy/xostingctl nginx` installs it only once the
# docs.xosting.net certificate exists (an empty placeholder before that).
server {
    listen __PUBLIC_IP__:443 ssl;
    http2 on;
    server_name doc.xosting.net;
    ssl_certificate     /etc/letsencrypt/live/docs.xosting.net/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/docs.xosting.net/privkey.pem;
    include snippets/xosting-ssl.conf;
    add_header Strict-Transport-Security "max-age=31536000" always;
    return 301 https://docs.xosting.net$request_uri;
}

server {
    listen __PUBLIC_IP__:443 ssl;
    http2 on;
    server_name docs.xosting.net;
    ssl_certificate     /etc/letsencrypt/live/docs.xosting.net/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/docs.xosting.net/privkey.pem;
    include snippets/xosting-ssl.conf;

    root /var/www/docs-xosting;
    index index.html;
    disable_symlinks on;
    charset utf-8;
    charset_types text/css application/javascript text/plain application/json application/xml;
    access_log /var/log/nginx/docs.xosting.net.access.log;
    error_log  /var/log/nginx/docs.xosting.net.error.log warn;
    error_page 404 /404.html;

    limit_req_status 429;
    limit_conn_status 429;

    gzip on;
    gzip_types text/css application/javascript text/plain application/json application/xml image/svg+xml;
    gzip_min_length 512;
    gzip_vary on;

    # Own files only; the search index is the one thing fetched. No inline code, Trusted Types on.
    set $docs_csp "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; font-src 'none'; object-src 'none'; media-src 'none'; frame-src 'none'; worker-src 'none'; manifest-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'; require-trusted-types-for 'script'; trusted-types 'none'; upgrade-insecure-requests";

    location /assets/ {
        limit_req zone=xosting_web burst=120 nodelay;
        if ($request_method !~ ^(GET|HEAD)$) { return 405; }
        add_header Content-Security-Policy $docs_csp always;
        add_header Strict-Transport-Security "max-age=31536000" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Cross-Origin-Resource-Policy "same-origin" always;
        # style.css and app.js are requested with ?v=<build>, so they can be cached
        add_header Cache-Control "public, max-age=86400" always;
        try_files $uri =404;
    }
    location ~ /\. { return 404; }
    location / {
        limit_req zone=xosting_web burst=60 nodelay;
        limit_conn xosting_conn 50;
        client_max_body_size 1k;
        if ($request_method !~ ^(GET|HEAD)$) { return 405; }
        add_header Content-Security-Policy $docs_csp always;
        add_header Strict-Transport-Security "max-age=31536000" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Permissions-Policy "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), payment=(), usb=(), interest-cohort=(), browsing-topics=()" always;
        add_header Cross-Origin-Opener-Policy "same-origin" always;
        add_header Cache-Control "no-cache" always;
        # one address per page: /python/flask -> /python/flask/
        rewrite ^(/[^.]*[^/])$ $1/ permanent;
        try_files $uri $uri/index.html =404;
    }
}
