# api.xosting.net -> api-gateway (included from xosting.conf once its certificate exists)
server {
    listen __PUBLIC_IP__:443 ssl;
    http2 on;
    server_name api.xosting.net;
    ssl_certificate     /etc/letsencrypt/live/api.xosting.net/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.xosting.net/privkey.pem;
    include snippets/xosting-ssl.conf;

    # Deposit receipts are up to WALLET_RECEIPT_MAX_MB (5 MB) plus multipart overhead.
    client_max_body_size 8m;

    limit_req zone=xosting_api burst=40 nodelay;
    limit_conn xosting_conn 60;
    limit_req_status 429;
    limit_conn_status 429;

    # Live support chat
    location /ws/ {
        proxy_pass http://xosting_api;
        include snippets/xosting-proxy.conf;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    # Metrics are internal only.
    location = /metrics { return 404; }

    location / {
        proxy_pass http://xosting_api;
        include snippets/xosting-proxy.conf;
    }
}
