# Production deployment — single host (AlmaLinux 9 / CloudLinux 9 + ISPmanager 6)

How xosting.net runs on `82.23.250.213` (`isp.xosting.net`): what is installed, where
things live, and how to operate, update, back up and restore it.

The host also runs **ISPmanager 6 Host** and **CloudLinux 9** for the shared-hosting
customers. ISPmanager owns nginx (80/443), Apache (127.0.0.1:8080), PowerDNS (53), MySQL,
PostgreSQL, Exim/Dovecot and the iptables firewall. The platform fits around it:

* `XOSTING_ISPMANAGER=1` in `.env` makes `deploy/xostingctl` and the backup script add
  [`infrastructure/docker-compose.ispmanager.yml`](../infrastructure/docker-compose.ispmanager.yml):
  no PowerDNS container (ISPmanager's answers on 53), pdns-sync talks to ISPmanager's
  PowerDNS API instead.
* The gateway listens on `127.0.0.1:8088` (`GATEWAY_PORT`), PostgreSQL on `127.0.0.1:5433`,
  Redis on `127.0.0.1:6380`, so ISPmanager's Apache (8080) and the customers'
  PostgreSQL (5432) keep their ports.
* Redis requires `REDIS_PASSWORD` from `.env` (`requirepass`): every service connects with
  `redis://:${REDIS_PASSWORD}@redis:6379/<db>`, and `redis-cli` inside the container
  authenticates through `REDISCLI_AUTH`. To change it: edit `.env`, then
  `deploy/xostingctl compose up -d --wait` (all services reconnect).

## Layout

```
/var/www/
├── xosting-backend/   this repo: API services, compose files, deploy/ (this directory)
├── xosting-v2/        landing page           -> https://xosting.net (www redirects)
├── auth-xosting/      sign-in / registration -> https://auth.xosting.net
├── my-xosting/        customer dashboard     -> https://my.xosting.net
├── admin-xosting/     admin panel            -> https://admin.xosting.net
├── bot-xosting/       static Telegram webhook manager -> https://bot.xosting.net
├── letsencrypt/       certbot webroot (ACME HTTP-01)
└── xosting/           ISPmanager account "xosting" (mail for xosting.net)
```

```
Internet ──443──> nginx (ISPmanager's; TLS, rate limits, security headers)
                    ├─ xosting.net        -> 127.0.0.1:3000 landing
                    ├─ auth.xosting.net   -> 127.0.0.1:3002 auth-web
                    ├─ admin.xosting.net  -> 127.0.0.1:3003 admin-web
                    ├─ my.xosting.net     -> 127.0.0.1:3004 my-web
                    ├─ api.xosting.net    -> 127.0.0.1:8088 api-gateway (REST + /ws/)
                    ├─ bot.xosting.net    -> static files; /tg/webhook -> 127.0.0.1:8095 webhook-bot
                    │                          └─ auth / billing (+worker, beat) / hosting /
                    │                             domain / support / notification services
                    │                             PostgreSQL 17, Redis 7, Mailpit
                    └─ customer sites     -> ISPmanager vhosts (Apache/LSAPI, CageFS, LVE)
Internet ──53───> PowerDNS (ISPmanager's)  <── pdns-sync (API, 172.30.0.0/24 only) <── domain_db
Internet ──1500─> ISPmanager panel (https://isp.xosting.net:1500)  <── hosting-service (API)
notification-service ──587 STARTTLS──> Exim (no-reply@xosting.net, DKIM)
```

Everything except nginx and ISPmanager runs in **one Docker Compose project** (`xosting`).
Every published container port binds to 127.0.0.1.

## Day-to-day operations

All commands run from `/var/www/xosting-backend` as root.

| Task | Command |
|---|---|
| Status | `deploy/xostingctl ps` |
| Logs | `deploy/xostingctl logs api-gateway` (any service name) |
| Deploy new code | `git -C <repo> pull` for the changed repos, then `deploy/xostingctl up` (build, restart, migrate) |
| Rebuild front-ends only | `deploy/xostingctl build-frontends` |
| Run migrations | `deploy/xostingctl migrate` |
| New platform admin | `deploy/xostingctl superuser` |
| Backup now | `deploy/xostingctl backup` |
| Reinstall nginx config | `deploy/xostingctl nginx` (fills in `PUBLIC_IP` and `GATEWAY_PORT` from `.env`, runs `nginx -t`, reloads) |
| Re-apply hosting plans | edit `deploy/ispmanager/plans.tsv` (+ billing `seed_plans.py`), then `deploy/ispmanager/presets.sh`, `deploy/ispmanager/inode-limits.sh` |
| Check plans match everywhere | `deploy/ispmanager/check-plans.sh` (billing = plans.tsv = ISPmanager presets; prints the plan table) |
| Test every plan end to end | `deploy/tests/plans-e2e.sh` (about 4 min; see [Hosting plans](#hosting-plans-ispmanager-presets--cloudlinux-lve)) |
| Install/update the ISPmanager plugin | `deploy/ispmanager/install-plugin.sh` (restarts the panel core only if a file changed) |
| MySQL Governor | `dbtop` (live usage per account), `dbctl list`, `dbctl list-restricted`, `dbctl unrestrict <account>` |
| Alert bot | `systemctl status xosting-alert`, log `/var/log/xosting-alert/bot.log`, update with `deploy/alert-bot/install.sh` (see [Emergency alert bot](#emergency-alert-bot)) |
| End-to-end check | `ADMIN_EMAIL=… ADMIN_PASSWORD=… deploy/tests/e2e-smoke.sh` (creates an `e2e-*@example.com` customer, see below) |
| Anything else | `deploy/xostingctl compose <docker compose args>` |

`xosting.service` (systemd) starts the stack at boot; containers also use
`restart: unless-stopped`.

## Configuration

* **`/var/www/xosting-backend/.env`** (mode 600, git-ignored) holds every secret and
  setting, generated at install time. It is included in the nightly backup.
  Host-specific keys: `XOSTING_ISPMANAGER=1`, `PUBLIC_IP`, `PDNS_API_KEY`, `PDNS_API_URL`,
  `GATEWAY_PORT=127.0.0.1:8088`, `POSTGRES_PORT=5433`, `REDIS_PORT=6380`,
  `TRUSTED_PROXIES=172.30.0.1/32`.
* `NEXT_PUBLIC_*` values in `.env` are compiled into the front-ends: after changing
  them run `deploy/xostingctl build-frontends`.
* Credentials created at install time (root only, mode 600). Change the passwords, then
  delete the files:
  * `/root/xosting-admin-credentials.txt`: platform admin `admin@xosting.net`.
  * `/root/xosting-ispmanager-account.txt`: ISPmanager user `xosting` and the
    `no-reply@` / `admin@xosting.net` mailboxes. The `no-reply@` password is also
    `SMTP_PASSWORD` in `.env`: change both together.
* hosting-service signs in to ISPmanager as the dedicated administrator `xostingapi`
  (`ISPMANAGER_USERNAME/PASSWORD`). ISPmanager creates administrators as uid-0 aliases in
  `/etc/passwd`; its shell is `/sbin/nologin`, SSH is key-only, FTP and Dovecot refuse uid 0.
  If you edit that administrator in the panel, check the shell again.

### Still to configure before taking real customers

| Item | Where | Today |
|---|---|---|
| Mail DNS at the registrar (Spaceship) | `mail` A, MX, SPF, DKIM, DMARC: see [Mail](#mail) | Not published: outgoing mail is likely to be marked as spam |
| CHECKOUT.UZ shop API key | see [Payments](#payments-checkoutuz-and-humo) | Enabled, but CHECKOUT.UZ rejects the key (401) |
| @HUMOcardbot linked to the HUMO card | see [Payments](#payments-checkoutuz-and-humo) | Not linked: HUMO Auto Pay is off, HUMO top-ups need a receipt |
| Off-host backups | see [Backups](#backups) | Same disk only |
| Domain registrar API key and company contact | see [Domains](#domains-automatic-registration-and-prices) | Not connected: domains sell at starting prices, paid orders wait for staff |

After editing `.env`: `deploy/xostingctl up`.

## Payments: CHECKOUT.UZ and HUMO

Customers top up their balance and pay orders from it. Only the methods in
`WALLET_DEPOSIT_METHODS` (`.env`, default `checkout,humo`) are offered; the API refuses the
others and the dashboard shows only what `GET /api/v1/billing/deposits/options` returns. To
add one later (e.g. `payme`): configure and enable its provider in Django admin, add it to
`WALLET_DEPOSIT_METHODS`, `deploy/xostingctl up`.

| Method | How it works | Who confirms |
|---|---|---|
| CHECKOUT.UZ (Payme, Click, Humo, Uzcard and the other banking apps on its page) | top-up invoice -> `create_payment` -> customer pays on checkout.uz -> webhook, re-checked with `status_payment` (and every 5 min by Celery) | automatic |
| HUMO, Auto Pay **on** | unique amount (+1..999 so'm) on a card from `HUMO_CARDS` -> customer transfers -> `billing-humo-listener` reads @HUMOcardbot -> credited | automatic; staff for the rest (below) |
| HUMO, Auto Pay **off** | full card number shown -> customer transfers and uploads the receipt | staff, admin.xosting.net -> To'lovlarni tasdiqlash |

**CHECKOUT.UZ:** Django admin (`https://api.xosting.net/api/v1/billing/admin/`, account from
`manage.py createsuperuser`) -> Payment providers -> CHECKOUT.UZ, `config`:
`{"api_key": "<the shop's API key>", "webhook_token": "<openssl rand -hex 32>"}`, tick
*is active*. The Kassa ID is not used anywhere. One payment is 1 000-10 000 000 so'm (the
dashboard and the API enforce it). Keep `expire_seconds` at most 86400: the top-up invoice
is voided after one day. Check the key without paying:
`deploy/tests/payments-e2e.sh` reports `CHECKOUT.UZ: ok` (a payment page is created, never paid).

**HUMO Auto Pay** needs, in this order:
1. A Telegram account whose phone number is the one the HUMO card's SMS notifications go
   to. Open @HUMOcardbot there, press "Telefon raqamimni yuborish"; the bot must list the
   card. (If it answers "Sizda HUMO kartalari mavjud emas", the numbers differ and the bot
   will never report a transfer.)
2. `.env`: `HUMO_CARDS`, `HUMO_CARD_HOLDER`, `HUMO_TG_API_ID`, `HUMO_TG_API_HASH`
   (my.telegram.org, same account), then
   `deploy/xostingctl compose --profile humo run --rm billing-humo-listener python manage.py humo_login`
   and put the printed string in `HUMO_TG_SESSION` (full access to that Telegram account:
   keep `.env` root-only). `xostingctl` starts the listener once `HUMO_TG_SESSION` is set.
3. Send a small real transfer and check that `billing-humo-listener` logs it
   (`deploy/xostingctl logs billing-humo-listener`), then switch *HUMO Auto Pay settings* on
   in Django admin. Until then HUMO works with receipts.

Only messages the bot sends count (anything the account itself types in the bot chat is
ignored and logged). What the bot cannot settle on its own is in admin.xosting.net ->
To'lovlarni tasdiqlash:
- *Kutilayotgan*: receipts to approve or reject, and HUMO transfers still waiting;
- an expired HUMO deposit (60 min without a matching transfer) can still be approved once
  the money is seen in the bank app; an exact transfer arriving up to 24 h late settles it
  automatically;
- *HUMO bot*: transfers that matched nothing (wrong amount, unknown payer). *Biriktirish*
  credits the amount actually received to the customer's deposit.

Each new receipt, expired HUMO deposit and unmatched transfer goes to @Xosting_Notice_bot
(see [Business notices bot](#business-notices-bot-xosting_notice_bot)). The alert bot
(`payments_url` in `/etc/xosting-alert/alert.conf`) alerts when receipts wait over an
hour, CHECKOUT.UZ refuses payments, or the listener stops while Auto Pay is on.

Test everything (no money moves; HUMO notifications are simulated, the test user is deleted):

    deploy/tests/payments-e2e.sh

## Website live chat

The chat bubble on xosting.net talks to support-service
(`/api/v1/support/chat/public/*`, no login; the visitor gets a per-conversation token kept
in the browser). Operators answer in **admin.xosting.net → Live chat**.

- The site shows **Onlayn** only while at least one operator has the admin panel open with
  the *Chat: Onlayn* switch on (topbar or Live chat page). The panel sends a heartbeat every
  20 s; presence expires 120 s after the last one, and closing the tab goes offline at once.
- Offline, visitors can still write (name, phone, message): the conversation waits in the
  Live chat list, and the alert bot reports visitors left unanswered for
  `chat_wait_warn_minutes` (default 2) when `chat_url` is set in `/etc/xosting-alert/alert.conf`.
- Limits (support-service settings): 6 new conversations per IP per hour, 30 messages per
  conversation per 10 minutes, 2000 characters per message; a hidden honeypot field drops bots.

## Password reset

`auth.xosting.net/forgot-password` → `POST /api/v1/auth/password/reset` (always 204, so
it does not reveal which emails have accounts) → notification-service emails a one-hour,
single-use link to `PASSWORD_RESET_URL` (default `https://auth.xosting.net/reset-password`)
→ `POST /api/v1/auth/password/reset/confirm` sets the password and signs out every session.
The email goes through the SMTP account in `.env`, so mail DNS (SPF/DKIM) must be right for
it to reach inboxes.

## Domains: automatic registration and prices

Customers buy, transfer in and renew domains in my.xosting.net; staff runs it in
admin.xosting.net > **Domenlar**. The upstream registrar is reached only from
domain-service and `domain-worker`, and its name never appears to customers.

* **Connect:** set `REGISTRAR_API_URL`, `REGISTRAR_API_KEY`, `REGISTRAR_API_SECRET` and
  `REGISTRAR_OPERATION_HEADER` in `.env`, then
  `deploy/xostingctl compose up -d domain-service domain-worker`. In admin > Domenlar >
  Sozlamalar press *Ulanishni tekshirish*, fill in the company contact, then
  *Narxlar va kursni yangilash*.
* **Prices:** registrar cost (USD, one year) x dollar rate (Central Bank, refreshed every
  12 h, or typed by staff) x (1 + markup, 15 % by default), rounded up to 1 000 so'm. A price
  typed for a zone wins. The list is published to Redis (`xosting:domain-prices`) for
  billing-service, so invoices always match the page.
* **Before the registrar is connected** the zones of `TLD_PRICES` stay on sale at those
  starting prices; paid orders wait as "To'xtab turibdi" in admin until it is connected.
  `.uz` is not sold. A zone the registrar lacks can still be added in admin as "sold by
  hand" (staff registers it and presses *Bajarildi*).
* **Jobs:** paid invoice -> job queued -> sent to the registrar -> polled -> nameservers set to
  ns1/ns2.xosting.net -> customer notified. Failures are retried (up to 8 times, backing off)
  and then shown to staff with a Telegram/email alert (`domain.action_required`).
* Registrar auto-renew is always off: renewals are invoiced by xosting.net.

## nginx (inside ISPmanager's nginx)

`deploy/xostingctl nginx` installs `deploy/nginx/xosting.conf` and `xosting-api.conf.inc`
into `/etc/nginx/conf.d/` and the snippets into `/etc/nginx/snippets/`. ISPmanager's
`nginx.conf` includes `conf.d/*.conf` before its own vhosts, and it never rewrites these
files. Rules the config follows so ISPmanager keeps working:

* **Server blocks listen on `82.23.250.213:80/443`**, like ISPmanager's generated vhosts
  (`listen 82.23.250.213:80;`). nginx never matches a wildcard `listen 80` server on a socket
  bound to a specific IP, so wildcard blocks would stop working as soon as ISPmanager
  creates its first customer site.
* The first server on `82.23.250.213:80` is a copy of ISPmanager's default server (its
  `vhosts-includes`, phpMyAdmin/Roundcube aliases, fallback to Apache). Bare-IP and
  unknown-host requests behave exactly as on a stock ISPmanager host.
* The first server on `82.23.250.213:443` closes unknown-host TLS requests (444).
* No `default_server` flags, no http-level timeouts or `limit_*_status`, and the WebSocket
  map variable is `$xosting_connection_upgrade`. Nothing collides with or changes
  ISPmanager's vhosts.

## TLS

Let's Encrypt certificates from **certbot in webroot mode** (`/var/www/letsencrypt`,
served by `snippets/xosting-acme.conf`, account `shamshodbekdev@gmail.com`):
`xosting.net` (+www), `auth.`, `my.`, `admin.`, `api.`, and `isp.xosting.net` (for mail).
ISPmanager's own Let's Encrypt (acme.sh) issues the panel's certificates; none of these
names belong to an ISPmanager site.

Mail and the panel use the same name, `isp.xosting.net`, and every port presents a
publicly trusted certificate (checked with and without SNI):

| Service | Ports | Certificate | Renewed by |
|---|---|---|---|
| nginx: xosting.net, www, auth., my., admin., api. | 443 | certbot, one per name | `certbot-renew.timer` (twice a day) |
| ISPmanager panel (ihttpd) | 1500 | ISPmanager's built-in **Panel settings → Control panel address → Certificates → Let's Encrypt** for `isp.xosting.net` (`/usr/local/mgr5/etc/ihttpd_lets.{crt,key}`, `sni` block in `ihttpd.conf`) | ISPmanager's acme.sh (cron `acmesh.certs.update`, 03:25 UTC) |
| ISPmanager panel by bare IP | 1500 | ISPmanager's ~7-day Let's Encrypt IP certificate (`etc/manager.crt`) | ISPmanager's acme.sh |
| Exim | 465 (TLS), 587 and 25 (STARTTLS) | certbot `isp.xosting.net`, copied into `/etc/exim/ssl/exim.{crt,key}` (default for any SNI) and `isp.xosting.net.{crt,key}` | certbot + deploy hook |
| Dovecot | 993, 995 (TLS), 143, 110 (STARTTLS) | same files (`ssl_cert = </etc/exim/ssl/exim.crt` in ISPmanager's `10-ssl.conf`) | certbot + deploy hook |

The two panel certificates live in separate files and `sni` blocks, so the IP
certificate's renewal never touches the `isp.xosting.net` one (tested on 2026-12-02 by
forcing a renewal of the IP certificate: the `isp.xosting.net` files and `ihttpd.conf`
stayed byte-identical). ISPmanager's self-signed originals are kept as
`/etc/exim/ssl/exim.{crt,key}.ispmanager-orig`; no ISPmanager configuration file was
edited for mail.

**ACME challenges.** `snippets/xosting-acme.conf` answers `/.well-known/acme-challenge/`
for all our names from certbot's webroot `/var/www/letsencrypt` and, if the file is not
there, from ISPmanager's `/usr/local/mgr5/www/letsencrypt`, so both clients validate
through nginx. (ISPmanager's acme pre-hook also tries to start its own server on port 80;
it cannot, nginx holds the port, and that is harmless: "already in use" in its log.)

**Renewal automation** ([`deploy/letsencrypt`](letsencrypt), installed by
`deploy/letsencrypt/install.sh`, idempotent):

* `/etc/letsencrypt/renewal-hooks/deploy/xosting-deploy-hook.sh` runs after every renewed
  certificate: `nginx -t` and reload nginx; for `isp.xosting.net` also
  `/usr/local/sbin/xosting-mail-cert --reload` (installs it for Exim and Dovecot after
  checking that key and certificate match, then reloads both).
* `xosting-cert-sync.timer` (daily 23:15 UTC = 04:15 Tashkent, after ISPmanager's renewal
  cron) runs `xosting-mail-cert` (re-installs and reloads only if the files differ, e.g.
  if ISPmanager rewrote `exim.crt`) and `/usr/local/sbin/xosting-panel-cert`: if the
  certificate ihttpd serves for `isp.xosting.net` differs from `ihttpd_lets.crt` (renewed
  on disk but not loaded), it restarts ihttpd. The panel is therefore not restarted by
  certbot: certbot never renews the panel's certificate.
* Everything is logged to `/var/log/xosting-cert-deploy.log`.

Check:

```bash
deploy/letsencrypt/check-tls.sh             # every port, with/without SNI: verify, issuer, expiry (exit 1 if bad or < 10 days)
certbot certificates
certbot renew --dry-run --run-deploy-hooks  # staging renewal of all six, runs the deploy hook (~6 min)
systemctl list-timers certbot-renew.timer xosting-cert-sync.timer
/usr/local/mgr5/sbin/mgrctl -m core ihttpd.certs elid=82.23.250.213   # panel certificates
```

The alert bot checks every certificate hourly (critical under 10 days).

TLS 1.2/1.3 only, HSTS, unknown hosts and bare-IP HTTPS closed with 444, `/metrics` not
exposed. No OCSP stapling: Let's Encrypt certificates no longer carry an OCSP URL.

## DNS

* Public DNS for `xosting.net` is at **Spaceship** (`launch1/2.spaceship.net`). All
  platform names point to 82.23.250.213.
* **ISPmanager's PowerDNS** (MySQL backend) answers on port 53. Its HTTP API is enabled by
  `/etc/pdns/pdns.d/xosting-api.conf` (from [`deploy/pdns/ispmanager-api.conf`](pdns/ispmanager-api.conf),
  loaded through the line `include-dir=/etc/pdns/pdns.d` appended to `/etc/pdns/pdns.conf`).
  It listens on port 8081 and accepts only 127.0.0.1 and the compose network
  (`webserver-allow-from`). The ISPmanager firewall rule "xosting pdns-sync -> PowerDNS API"
  opens 8081 to 172.30.0.0/24 only. If an ISPmanager update rewrites `pdns.conf`, re-add the
  `include-dir` line and `systemctl restart pdns`.
* **pdns-sync** reconciles every 30 s: each domain in `active` or `pending_registration`
  gets a zone with NS ns1/ns2.xosting.net and the customer's records from domain_db. It
  only touches zones it created (PowerDNS `account = xosting-domain-service`), never
  ISPmanager's zones.
* ISPmanager holds **no `xosting.net` zone** (removed 2026-12-03): while it existed,
  ISPmanager refused every customer site under `xosting.net` ("insufficient permissions
  to access the website"), and free addresses need those sites. Its records, including
  the DKIM key, SPF, DMARC, MX and CAA that Spaceship still lacks, are kept in
  [`deploy/dns/xosting.net.zone`](dns/xosting.net.zone). Do not add the zone back in
  ISPmanager; if `xosting.net` is ever delegated to ns1/ns2.xosting.net, serve it from
  PowerDNS directly (like pdns-sync's zones), not as an ISPmanager domain.
* **Free addresses** (`<name>.xosting.net`, one per hosting account, hosting-service
  `app/subdomains.py`) need one record at Spaceship: `*.xosting.net A 82.23.250.213`
  (explicit records such as `my`, `api`, `isp` keep precedence over the wildcard).
  ISPmanager creates a zone `<name>.xosting.net` per site in its local PowerDNS; it is
  never delegated and does no harm. Customer sites live under the dashboard's domain, so
  names that could pass for the platform (`admin`, `login`, `pay`, anything containing
  `xosting`...) are reserved there.
* ISPmanager DNS defaults (for new customer zones): NS `ns1.xosting.net. ns2.xosting.net.`,
  SOA contact `hostmaster@xosting.net`, one MX `mail`.

**DNS records required at the registrar** for customer domains to resolve:
`ns1.xosting.net A 82.23.250.213` and `ns2.xosting.net A 82.23.250.213` (both present).
Both names point to one server, so there is **no DNS redundancy**.

## Mail

The ISPmanager account `xosting` owns the mail domain `xosting.net` (DKIM selector
`dkim`, 2048-bit; DMARC `p=none`). Mailboxes: `no-reply@` (the platform's sender) and
`admin@` (aliases `postmaster@`, `hostmaster@`, `abuse@`). Webmail: Roundcube through
ISPmanager. IMAP/SMTP host: `isp.xosting.net`.

notification-service sends through Exim: `SMTP_HOST=isp.xosting.net`, `SMTP_PORT=587`,
`SMTP_TLS_MODE=starttls` (certificate verified), `SMTP_USERNAME=no-reply@xosting.net`.
Mailpit still runs (`ssh -L 8025:127.0.0.1:8025`) for debugging. To use it again, set
`SMTP_HOST=mailpit SMTP_PORT=1025 SMTP_TLS_MODE=none` and empty the SMTP credentials.

**Add at Spaceship** so mail is delivered and not marked as spam:

```
mail.xosting.net         A    82.23.250.213
xosting.net              MX   10 mail.xosting.net.
xosting.net              TXT  "v=spf1 ip4:82.23.250.213 a mx ~all"
dkim._domainkey          TXT  (value: dig +short @127.0.0.1 dkim._domainkey.xosting.net TXT)
_dmarc.xosting.net       TXT  "v=DMARC1; p=none; aspf=r; sp=none"
```

Also ask the VPS provider to set the PTR (reverse DNS) of 82.23.250.213 to `isp.xosting.net`.

## Hosting plans (ISPmanager presets + CloudLinux LVE)

Customers can see and order exactly ten plans: Nano, Mini, Start, Plus, Standard (marked
popular), Smart, Expert, Max, Mega and Ultra. Business, Premium and Ultimate were sold until
2026-12-12: they are retired (`is_active = false` in billing, `RETIRED_PLANS` in
`seed_plans.py`). Customers already on them keep the plan, its price and its limits
(renewals do not need an active plan) until they change plan; their presets stay in
`plans.tsv`. `express` is the internal staff plan. It exists only as an ISPmanager preset:
it is not in the billing catalogue, so the website cannot list it and
`POST /billing/subscriptions` refuses it (400). `HOSTING_PLAN_PRESETS` in `.env` (and the
default in `hosting-service/app/config.py`) maps every billing code, retired ones too, to
its preset (`hosting-nano` → `nano`, …).

| Plan | Price UZS/mo (yearly, per mo) | Disk | CPU | RAM | Sites | DBs | Mailboxes | Files (inodes) | Backup |
|---|---|---|---|---|---|---|---|---|---|
| Nano | 5 000 (4 000) | 2 GB | 50 % | 512 MB | 1 | 1 | 1 | 50 000 | no |
| Mini | 8 000 (6 400) | 5 GB | 50 % | 512 MB | 2 | 2 | 3 | 100 000 | no |
| Start | 12 000 (9 600) | 10 GB | 75 % | 768 MB | 3 | 3 | 5 | 150 000 | no |
| Plus | 15 000 (12 000) | 15 GB | 100 % | 1 GB | 5 | 5 | 10 | 200 000 | yes |
| Standard | 20 000 (16 000) | 20 GB | 100 % | 1.25 GB | 8 | 8 | 15 | 250 000 | yes |
| Smart | 30 000 (24 000) | 30 GB | 125 % | 1.5 GB | 12 | 12 | 30 | 300 000 | yes |
| Expert | 45 000 (36 000) | 45 GB | 150 % | 2 GB | 20 | 20 | 60 | 450 000 | yes |
| Max | 70 000 (56 000) | 70 GB | 175 % | 2.5 GB | 35 | 35 | 120 | 700 000 | yes |
| Mega | 85 000 (68 000) | 100 GB | 200 % | 3 GB | 60 | 60 | 250 | 900 000 | yes |
| Ultra | 100 000 (80 000) | 150 GB | 250 % | 4 GB | unlimited | unlimited | unlimited | 1 200 000 | yes |

The same figures live in four places, and must stay equal:

| Where | File | What it drives |
|---|---|---|
| Billing catalogue | `services/billing-service/apps/billing/management/commands/seed_plans.py` (applied by `xostingctl migrate`) | prices, what is sold, the plans API the dashboard reads |
| Panel | [`deploy/ispmanager/plans.tsv`](ispmanager/plans.tsv), applied by `presets.sh` | ISPmanager presets: sites/DNS/mail domains (DNS = sites + 1, for the free address alias), mailboxes, DBs, disk (`limit_quota`), LVE |
| Landing page | `xosting-v2/messages/*.json` (`Pricing.plans.*.features`) | xosting.net pricing cards |
| Dashboard fallback | `my-xosting/src/lib/dashboard/plans.ts` | used only if the plans API is down |

`deploy/ispmanager/check-plans.sh` compares billing, `plans.tsv` and the live presets and
exits 1 on a difference.

**How limits are enforced:**

| Limit | Enforced by |
|---|---|
| Disk | preset `limit_quota` → XFS **group** quota on the account's group (set by ISPmanager) |
| Files (inodes) | XFS **user** quota set with `cl-quota` by `deploy/ispmanager/inode-limits.sh` (ISPmanager has no real inode limit) |
| CPU, RAM, IO, NPROC, EP | CloudLinux LVE from the preset |
| Sites, DBs, mailboxes | ISPmanager user limits from the preset |

Inode limits are applied by the plugin function `xosting.apply_limits`, which hosting-service
calls right after provisioning, and cleared (`clear=yes`) right before `user.delete`.
ISPmanager leaves user quotas of deleted accounts behind, and the next account given that
UID would inherit them. `xosting-inode-limits.timer` re-applies every account's limit
every 15 minutes and clears limits left on UIDs without a user; it logs to
`/var/log/xosting-inode-limits.log`. UIDs ≤ 1000 are never touched. Docker's UID 1000
(`almalinux`) has no quota at all; `plans-e2e.sh` checks this.

**Order → account.** The customer orders and pays on my.xosting.net. billing-service then
publishes `subscription.activated`, which carries plan, domain (`resource_ref`) and user.
hosting-service consumes the event stream (consumer group `hosting-service`) and drives
the account from billing's subscription events:

| Billing event | Account action |
|---|---|
| `subscription.activated` | create the account in ISPmanager, then apply its inode limit |
| `subscription.suspended` (unpaid renewal) | suspend |
| `subscription.reactivated` (renewal paid) | resume |
| `subscription.expired` (cancelled, period over) | terminate |

Delivery is at-least-once and the handlers are idempotent. A panel error leaves the event
pending, and it is retried 5 times. Events left pending by a dead process are taken over
after 5 minutes. Staff can still suspend, resume or terminate through
`/api/v1/hosting/accounts/{id}/…`. Customers never receive a panel password by mail: on
**My services → Panel password** the dashboard sets a new one and shows it once
(`POST /api/v1/hosting/accounts/{id}/password`).

**Test every plan:** run `deploy/tests/plans-e2e.sh`. It uses the public API with the
browser apps' Origin headers. It checks:
- **Catalogue:** the catalogue on the API and on xosting.net in all four languages, and that `express` is refused.
- **Order:** a deposit approved by a temporary support-staff user, then order and pay for each plan.
- **Limits:** provisioning by event, then the preset, LVE limits and disk and inode quotas against `plans.tsv`.
- **Panel access:** the customer sets a panel password and logs in to the panel.
- **Enforcement:** writes past the disk limit and file creation past the inode limit both fail with `EDQUOT`.
- **Lifecycle:** suspend (panel login refused), resume, and terminate (user, LVE and quota limits removed).

The test deletes everything it created, also on failure; `KEEP=1` keeps it. By default it
tests the plans with up to 20 GB of disk (nano mini start plus standard): the disk check
fills each account to its limit, so `PLANS="smart expert max mega ultra"` needs that much
free disk (up to 150 GB for Ultra). Last run 2026-12-12: 171/172 (one inode count off by 2
while provisioning settled; the rerun of nano passed 51/51), and `plan-change-e2e.sh`
(start -> standard -> start, upgrade to Smart in the dashboard) 37/37.

LVE details per preset (`IO`, `NPROC`, `EP` are not shown to customers):

| Preset | IO | NPROC | EP |
|---|---|---|---|
| start | 1 MB/s | 50 | 10 |
| business | 2 MB/s | 100 | 20 |
| premium | 4 MB/s | 150 | 30 |
| ultimate | 8 MB/s | 200 | 50 |
| express (staff) | 32 MB/s | 400 | 100 (CPU 400 % = 4 cores, RAM 4 GB, no disk/inode limit) |

Every preset has CageFS, SSL, shell (inside CageFS), Git, Composer, PHP (LSAPI, default
8.4; 5.6/7.4/8.1/8.2/8.3 available), Node.js (default 22) and Python (default 3.12;
3.10–3.14 in `/opt/ispmanager/pythonX.Y`) enabled. Check a user's limits with `lvectl list`.

Runtimes available to customers:

| | |
|---|---|
| PHP | alt-php 5.6, 7.4, 8.1–8.4 via LSAPI. `pdo`, `mysqli`, `pdo_mysql`, `pgsql`, `pdo_pgsql`, `igbinary`, `redis` enabled for 8.2–8.4 |
| MySQL | 8.0, local only. Per-account limits by MySQL Governor, see [MySQL Governor](#mysql-governor) |
| PostgreSQL | 13 through ISPmanager, local only: 5432 is dropped by the firewall rule "PostgreSQL: local only" except from the server's own addresses. PostgreSQL 13 is past upstream EOL: plan an upgrade |
| Node.js | 22 (`node`, `npm` inside CageFS), ISPmanager Node.js sites |
| Python | 3.10–3.14 |
| Redis | `redis-server` 7.2 inside CageFS, **one private instance per account** (no shared server, so tenants cannot read each other's keys), counted against the account's LVE limits: `redis-server --port 0 --unixsocket ~/.redis.sock --unixsocketperm 700 --daemonize yes --dir ~ --pidfile ~/.redis.pid` |

### MySQL Governor

`db_governor` (enabled at boot) watches every MySQL account; MySQL is CloudLinux's
governor build (`cl-MySQL80`, `8.0.46-cll-lve`). Config: `/etc/container/mysql-governor.xml`
(root, 600; included in the nightly config backup). It connects as ISPmanager's MySQL
administrator `ispmgr`, written there by `mysqlgovernor.py --update-config-auth`.

| Account | CPU % (current/short/mid/long) | Read / write MB/s |
|---|---|---|
| default (every customer) | 100/90/80/70 (one core) | 50/40/30/20 |
| xosting (staff, `express`) | 400/380/350/300 | 100/90/80/70 |

The four values are checked over the current, 15 s, 60 s and 300 s averages. Mode `abusers`:
an account over a limit is restricted (`dbctl list-restricted`, `dbtop` cause `R/…`) and
its MySQL queries run inside **the account's own LVE**, so they get the plan's CPU/IO (a
Start account: 10 % of a core) until the restriction expires (60 s, 15 min, 1 h, 1 day as
it repeats). The MySQL users of ISPmanager (`ispmgr`, `coremgr`), PowerDNS and Roundcube
are ignored, so DNS, webmail and the panel are never throttled.

Limits for one account: `dbctl set default ...` works. **`dbctl set <account>` fails on
ISPmanager** (CloudLinux's ISPmanager plugin cannot list panel users): add a
`<user name="<account>" mode="restrict">` block with `<limit name="cpu|read|write" .../>`
(read/write in bytes/s) to the XML and `systemctl restart db_governor`, like `xosting`.

**User map.** Governor can only move queries into an LVE if it knows which account a
MySQL user belongs to. CloudLinux's generator (`mysqlgovernor.py --dbupdate`) does not
support ISPmanager and writes nothing; without a map, restrictions are logged but throttle
nothing. [`deploy/ispmanager/dbgovernor-map.sh`](ispmanager/dbgovernor-map.sh) builds
`/etc/container/dbuser-map` from ISPmanager's database owners and the MySQL grants, and
restarts `db_governor` when it changes. `xosting-dbgovernor-map.timer` runs it every
5 minutes, so a database a customer creates is limited within 5 minutes.

Verified 2026-12-02 with a temporary Start account: 3 parallel CPU-bound queries were
restricted within 10 s; with the map in place they were held to about 10 % CPU in total,
and the same query took 17.8 s unrestricted and 196.5 s restricted.

**Terminating accounts.** ISPmanager's `user.delete` blocks in `lvectl delete <uid>` while
Governor holds the account's queries in its LVE. The platform's terminate therefore first
calls `func=xosting.release_mysql` (the xosting.net ISPmanager plugin,
[`deploy/ispmanager/plugin`](ispmanager/plugin), installed by
`deploy/ispmanager/install-plugin.sh`): it lifts the Governor restriction, kills the
account's MySQL connections (MySQL users taken from the same map, built fresh), waits up to
15 s for them to end, and logs to `/var/log/xosting-release-mysql.log`. Administrators only:
plugin functions are otherwise callable by every panel user. If the call fails (for example
a panel without the plugin), hosting-service logs a warning and still attempts the delete.
Verified 2026-12-02: a restricted Start account with 3 running heavy queries was terminated
through the platform in 9.4 s (before: `user.delete` hung for minutes).

### Disk quotas

`/` is XFS. XFS turns quotas on **only at mount time**, so they need the kernel argument
`rootflags=usrquota,grpquota`. The `usrquota,grpquota` options in `/etc/fstab` alone do
nothing for `/`: on a boot without the kernel argument, the remount ignores them and `/`
comes up read-write without quotas (tested on a scratch XFS image). ISPmanager uses
user and group quotas (`usrquota,grpquota`), not project quotas.

**State: enforced and permanent since 2026-12-02.** ISPmanager's quota setup had put
`rootflags=usrquota,grpquota` in the boot entries, `/etc/default/grub` and
`/etc/kernel/cmdline`. For the first quota boot it was moved to a one-shot entry
(`grub2-reboot`), with the default entry kept as a fallback. Backup of the originals:
`/root/boot-backup-20261202-154505/`. That boot passed every check below. The argument was
then put back everywhere and the one-shot entry removed. Kernels installed later
(`dnf-automatic`, e.g. 5.14.0-741.29.1 on 2026-12-03 06:11 UTC) get it from
`/etc/kernel/cmdline`:

```bash
F=rootflags=usrquota,grpquota
grubby --update-kernel=ALL --args="$F"
grep -q "$F" /etc/default/grub || sed -i "s/^\(GRUB_CMDLINE_LINUX=\".*\)\"$/\1 $F\"/" /etc/default/grub
grep -q "$F" /etc/kernel/cmdline || sed -i "1s/$/ $F/" /etc/kernel/cmdline
rm -f /boot/loader/entries/71eaa66db3d8a7bf19f8bcef852184aa-5.14.0-741.28.1.el9_9.x86_64-quota.conf
grep -c "$F" /boot/loader/entries/*.conf /etc/default/grub /etc/kernel/cmdline   # each 1
```

**Check after any reboot** (the alert bot reports quota state after each boot):

```bash
grep -o 'rootflags=[^ ]*' /proc/cmdline      # rootflags=usrquota,grpquota
findmnt -no OPTIONS /                        # ...,usrquota,grpquota
xfs_quota -x -c state /                      # User + Group quota: Accounting ON, Enforcement ON
grubby --info=ALL | grep -c rootflags=usrquota,grpquota   # one per kernel
```

If a boot ever comes up without quotas, nothing breaks, but limits are not enforced. Fix
the boot entry with the commands above and reboot.

Plan limits (disk per preset, inodes per account) are described in
[Hosting plans](#hosting-plans-ispmanager-presets--cloudlinux-lve). Docker containers run
as UID 1000 and 10001, and ISPmanager accounts start at 1010, so container files are never
charged to a customer's quota. Keep it that way: never give an ISPmanager account UID 1000
or 10001, and never put a quota on them.

## Security

| Layer | Setting |
|---|---|
| Firewall | **ISPmanager-managed iptables** (`Firewall iptables` in ispmgr.conf; firewalld stays off). Public: 20-22, 25, 53, 80, 443, 110, 143, 465, 587, 993, 995, 1500, 35000-35999 (passive FTP). Added through ISPmanager: 8081 from 172.30.0.0/24 only; 5432 dropped except from the server's own addresses. Docker-published ports bypass iptables INPUT, which is why every container port is bound to 127.0.0.1 |
| SSH | Key-only: `/etc/ssh/sshd_config.d/00-hardening.conf` (no passwords, root by key) + `10-xosting-hardening.conf` (MaxAuthTries 3, no X11/agent forwarding, local port forwarding only for `ssh -L` tunnels, idle timeout) |
| fail2ban | `/etc/fail2ban/jail.local` (ISPmanager defaults) + `jail.d/90-xosting.local`: sshd (3 tries), nginx-http-auth, nginx-botsearch, nginx-limit-req, recidive (1 week); incremental bans up to 1 week. The administrator's SSH IP is in `ignoreip` |
| Updates | `dnf-automatic.timer` installs security updates daily |
| Users | `deploy` (wheel, docker) for key-based logins (root's keys copied), password locked |
| Containers | Services run as non-root; front-ends and pdns-sync have read-only root filesystems, `no-new-privileges`, all capabilities dropped |
| Customers | CageFS for every preset, LVE limits, MySQL Governor, PHP per-user via LSAPI |
| SELinux | Disabled (as installed by CloudLinux/ISPmanager) |


### Automatic attack blocking and malware scans (deploy/security)

`deploy/security/install.sh` (root, re-runnable) installs:

| What | Detail |
|---|---|
| fail2ban `xosting-scanners` | 2 requests for `.env`, `.git/`, `.svn/`, whole-site archives (`site.zip`, `backup.sql`...), `eval-stdin.php`... on any site (platform and customer logs) within 1 h: banned 1 day, growing up to a week |
| fail2ban `xosting-wp-login` | 10 POSTs to `wp-login.php` / `xmlrpc.php` in 2 min: 1 h |
| fail2ban `exim`, `dovecot`, `proftpd` | mail and FTP password guessing |
| fail2ban `recidive` | banned 3 times in a day: every port for a week (now with iptables; it used firewalld, which is off) |
| `xosting-f2b-refresh.timer` | reloads the web jails when a site log appears (fail2ban expands globs only at start) |
| sysctl `95-xosting-hardening.conf` | SYN cookies, no redirects/source routing, loose rp_filter (Docker-safe), dmesg/kptr/ptrace/BPF restrictions |
| ClamAV | `xosting-malware-scan` daily (changed files) and weekly (all), report only: `/var/lib/xosting-malware/report.json`; the alert bot sends new findings to Telegram |

The server's own IP, the Docker network and the administrator IP are never banned
(`ignoreip` in `90-xosting.local`). Unban: `fail2ban-client set <jail> unbanip <ip>`.

## Backups

`xosting-backup.timer` runs `deploy/backup/xosting-backup.sh` every night at 03:15
(`systemctl list-timers xosting-backup.timer`). Each run writes
`/var/backups/xosting/<UTC timestamp>/` (mode 700) and keeps 14 days:

| File | Content |
|---|---|
| `postgres-all.sql.gz` | `pg_dumpall`: roles + all five platform databases (deposit receipts are stored in billing_db) |
| `<db>.dump` | per-database `pg_dump -Fc` for selective restore |
| `redis.rdb` | Redis snapshot (event stream, Celery queues) |
| `pdns-mysql.sql.gz` | ISPmanager's PowerDNS database (all zones), dumped with PowerDNS's own DB credentials |
| `config.tar.gz` | `.env`, nginx, Let's Encrypt, fail2ban, sshd drop-ins, `/etc/pdns`, systemd units |
| `SHA256SUMS` | integrity check: `sha256sum -c SHA256SUMS` |

Customer hosting accounts (files, mail, MySQL/PostgreSQL) are backed up by **ISPmanager's
own backup** (presets have `backup=on` except Start): full copies to `/var/backup` every day
at 03:00, last 7 kept (`/usr/local/mgr5/etc/backup.conf`; reports in
`/usr/local/mgr5/var/backup2_report/`). First run verified 2026-12-02 (full, 12 MB).

### Offsite copy (S3)

`xosting-offsite.timer` (04:30, after both backups) runs `deploy/backup/xosting-offsite.sh`:
`/var/backups/xosting` → `platform/` and ISPmanager's `/var/backup` → `hosting/` in an
S3-compatible bucket (Backblaze B2, Cloudflare R2, Wasabi, …). Files are encrypted on the
server before upload (rclone crypt: contents and names), every upload is verified with
`rclone cryptcheck`, and offsite copies older than `OFFSITE_RETENTION_DAYS` (30) are deleted.

Setup: `deploy/backup/install-offsite.sh` (installs rclone and the timer, creates
`/etc/xosting-offsite/offsite.env` with fresh `CRYPT_PASSWORD`/`CRYPT_SALT`), then fill in the
`S3_*` values and run `systemctl start xosting-offsite.service` once. **Keep a copy of the two
CRYPT values outside this server** — without them the offsite copies cannot be decrypted.
The alert bot warns while S3 is not configured and alerts when the last good copy is older
than `offsite_max_age_hours` (30) or the run failed.

    deploy/backup/xosting-offsite.sh list                       # what is stored
    deploy/backup/xosting-offsite.sh restore platform/<timestamp> /root/restore
    deploy/backup/xosting-offsite.sh restore hosting /root/restore-hosting

On a new server: copy `offsite.env` back to `/etc/xosting-offsite/`, install rclone, restore.

### Restore

```bash
cd /var/www/xosting-backend; B=/var/backups/xosting/<timestamp>
deploy/xostingctl compose stop                      # stop writers
deploy/xostingctl compose up -d postgres redis
# One database (e.g. billing), replacing its contents:
deploy/xostingctl compose exec -T postgres pg_restore -U postgres -d billing_db --clean --if-exists < $B/billing_db.dump
# Or everything, on an empty postgres volume:
#   docker volume rm xosting_postgres-data; deploy/xostingctl compose up -d postgres
#   gunzip -c $B/postgres-all.sql.gz | deploy/xostingctl compose exec -T postgres psql -U postgres -d postgres
# PowerDNS zones (ISPmanager's database):
#   gunzip -c $B/pdns-mysql.sql.gz | mysql powerdns
deploy/xostingctl start
```

## Business notices bot (@Xosting_Notice_bot)

Staff/owner messages in Uzbek (Tashkent time, so'm amounts, link to the matching
admin.xosting.net section) for: new registrations; successful, large (over
`NOTICE_LARGE_DEPOSIT`, default 1 000 000 so'm), rejected, failed and expired top-ups;
new receipts to approve; unmatched HUMO transfers; new tickets (full text) and customer
replies; new orders, activations, plan changes, cancellations, suspensions for
non-payment and overdue invoices; staff/admin sign-ins from a new IP and new
staff/admin accounts; a daily summary at 09:00 for the previous day.
Server and security alerts stay in @Danger_Warning_Robot (next section).

How it works: services publish events on the Redis stream `xosting.events`. In
billing-service, `apps/notices`: Celery beat runs `notices.pump_events` every 10 s.
It reads the stream through the consumer group `billing-notices`, which starts at
events published after its creation and never replays history. It queues one
`notices.deliver_event` task per event, and that task renders the text. Then
`notices.send_notice` sends it to each chat, with retries and backoff (honouring
Telegram's `retry_after`). Each part is sent at most once, keyed in Redis by
event, chat and part. Messages over 4096 characters are split. Customer requests
never wait for Telegram. Customer details come from auth-service
`/internal/v1/users/<id>/contact`. Summary counts come from
`/internal/v1/stats` in auth-service and support-service.

| Setting (.env) | Meaning |
|---|---|
| `NOTICE_BOT_TOKEN` | bot token (only billing-worker gets it; empty = notices off) |
| `NOTICE_CHAT_IDS` | recipients, comma-separated (default `8993053917,6586600123`) |
| `NOTICE_ADMIN_URL`, `NOTICE_LARGE_DEPOSIT` | link base, "large top-up" threshold |

Every recipient must press **Start** in @Xosting_Notice_bot once; otherwise Telegram
answers "chat not found" (logged as `notice rejected by Telegram`, not retried).
Apply changes: `deploy/xostingctl compose up -d auth-service support-service
billing-service billing-worker billing-beat`. Logs: `deploy/xostingctl logs billing-worker`.
The admin site has no per-record URLs yet, so links open the section (payments, support...).
Plan changes: the platform has no plan-change flow yet; the
`subscription.plan_changed` notice is ready for when one publishes that event.

## bot.xosting.net (Telegram webhook manager)

Free public static page (no registration) for `getMe`, `getWebhookInfo`, `setWebhook`
(incl. self-signed certificate upload) and `deleteWebhook`. Source: `deploy/bot-site/public`
(vanilla JS ES modules, UZ default / RU / EN, dark/light, no build step).

**The bot token never reaches our server.** The browser calls `https://api.telegram.org`
directly. Verified on 2026-12-03 for all four methods: preflight `204` and every
response, errors included, carry `access-control-allow-origin: *`. A `FormData` POST is a
CORS simple request, so multipart certificate upload works with no proxy. The CSP allows
`connect-src https://api.telegram.org` only, `script-src 'self'`, no inline code,
Trusted Types enforced, no third-party assets and no analytics. The token is kept in memory
only, unless the user ticks "remember" (localStorage, with a clear button).

```bash
deploy/xostingctl bot-site   # publish deploy/bot-site/public -> /var/www/bot-xosting (root:root, 644)
deploy/xostingctl nginx      # installs conf.d/xosting-bot.conf.inc (placeholder until the cert exists)
```

* nginx: `deploy/nginx/xosting-bot.conf.inc`, included from `xosting.conf`; port 80 is in the
  shared ACME + redirect server. GET/HEAD only, `Cache-Control: no-cache`, logs in
  `/var/log/nginx/bot.xosting.net.*.log` (they never contain tokens).
* TLS: certbot webroot `bot.xosting.net` (ECDSA), renewed by `certbot-renew.timer`; the deploy
  hook reloads nginx.
* Alert bot: `https://bot.xosting.net/` in `https_urls`, `bot.xosting.net:443` in `tls_endpoints`.
* Test: `deploy/tests/bot-site-e2e.sh [/root/test-bot-token.txt]` drives the live page in
  headless Chromium (Playwright image) with a real test bot. The token file is mounted read-only
  and never printed. It covers every function and option, validation, certificate upload, the
  token never leaving for anything but api.telegram.org, no CSP/console errors, UZ/RU/EN,
  dark/light and mobile, and it ends with the bot's webhook deleted. Run on 2026-12-03 with
  @Sinov73bot: 62/62 passed.
* After changing `allowed_updates` or the getMe fields in a new Bot API version, update
  `UPDATE_TYPES` / `FIELDS` in `assets/i18n.js`. Unknown fields are still shown.

Cross-browser smoke test, no token needed (Chromium, Firefox, WebKit/Safari; desktop, phone, and
a browser without the Clipboard API like Telegram's in-app one; Bot API mocked):
`deploy/tests/bot-site-smoke.sh` (56 checks). CSS keeps a plain-colour fallback before every
`color-mix()` so buttons stay visible on browsers older than Chrome 111 / Safari 16.2; copying
falls back to `execCommand` where the Clipboard API is missing.

## Free hosting trial (one customer)

```bash
docker exec xosting-billing-service-1 python manage.py grant_trial XN-41BA80 \
    --user-id <full user uuid> --plan hosting-start --hours 24
```

* The client code is the one the dashboard shows. The user id must match it (look it up in
  `auth_db.accounts_user`).
* The hosting is provisioned at once on the next `xsN.xosting.net` address, with no invoice.
  The customer gets an e-mail with the end time.
* `billing.end_trials` runs every minute. When the trial ends it suspends the account and
  issues one invoice for a full period, and the customer gets a "pay or choose another plan"
  message. Paying restores the same account (files kept) for a period counted from the
  payment.
* One trial per customer; 1 hour to 30 days.

### Self-service: 24 hours free on the first hosting order

The my.xosting.net checkout offers "24 soat bepul sinab ko'rish" (chosen by default) to a
customer who never had hosting or a trial. It starts the same trial as above, from
`POST /api/v1/billing/subscriptions/trial` (`GET` tells whether the customer may):

* One per account: refused once the account had a trial or any paid/suspended hosting.
  An unpaid hosting order of the customer is replaced (cancelled) by the trial.
* Free address or the customer's own domain only (buying a new domain needs payment).
* When it ends the period the customer chose (monthly/yearly) is invoiced; nothing is
  charged automatically.
* `.env`: `TRIAL_SELF_SERVICE_HOURS` (default 24, `0` turns the offer off) and
  `TRIAL_DAILY_LIMIT` (default 30 trials started per 24 h across all customers, against
  sign-up abuse).
* Admin > Buyurtmalar marks such orders "Bepul sinov".
* Test: `deploy/tests/trial-e2e.sh` (18 checks, browser + panel + the end of the trial;
  deletes everything it creates).

## E-mail: delivery and address confirmation

The platform's e-mails (codes, invoices, password reset, hosting ready) go from
`no-reply@xosting.net` through exim on this server (`SMTP_*` in `.env`). Exim signs them with
DKIM (`/etc/exim/ssl/xosting.net.private`, selector `dkim`). Gmail, Yandex and Mail.ru accept
them only when the public DNS of xosting.net has these records:

| Type | Name | Value |
|---|---|---|
| TXT | `@` | `v=spf1 ip4:82.23.250.213 mx ~all` |
| TXT | `dkim._domainkey` | `v=DKIM1; k=rsa; s=email; p=MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAs9BztskpYKIHxpggW7ajmCZ7NMXCy/vgJMJIn+c0I7Op5CKAh/dRC2nqxrE4SN/Jnnj6Nbecca7Y6g+oBs1qHHBOZ5VUyb5camKI8bL5RHxDBFqMPpitl5QaOKSglCY6xCQNITdy841A/2utzQ+YRejD44Jrpsc6IdpoWKA10n8BcYrgousOlhuCcm1AHavMLtg42Tj2/8T7jCoClOXm8oCACKfExcYKgMXjSpROLfAlNU86YgiSGKL3aZJ24nzh9NfPsgpvjD48MM/YxQab1APQtJCpR3n0vd1NtMckSIRV37anPtpmnLsK5QeBozFnB43Q/gdKrA5HkzDTeq7/BwIDAQAB` |
| TXT | `_dmarc` | `v=DMARC1; p=none; rua=mailto:admin@xosting.net; adkim=r; aspf=r` |
| MX | `@` | `isp.xosting.net` (priority 10) |
| PTR | `82.23.250.213` | `isp.xosting.net` (set at the server provider, not in DNS) |

`deploy/tests/mail-dns-check.sh` checks them all (with Cloudflare and Google resolvers).
After a week of clean reports, DMARC can go to `p=quarantine`.

**Confirming the address.** Sign-up e-mails a 6-digit code and opens
auth.xosting.net/verify-email:
- the code is valid for 15 minutes and allows 5 wrong tries;
- a new code can be asked for after 60 s, up to 10 a day;
- only a salted HMAC of the code is stored.

These limits are set in `.env` with `EMAIL_CODE_*`.

The confirmed state:
- is stored in `email_verified` and is a claim of the JWT;
- is also set by a completed password reset.

Unconfirmed customers see a reminder in my.xosting.net. The free hosting trial needs a
confirmed address (`reason: verify`).

To e-mail every unconfirmed customer a link to the confirmation page, run the command
below. Leave out `--dry-run` to send. A customer reminded in the last 7 days is skipped, so
a repeated run sends nothing new.

```
deploy/xostingctl compose exec -T auth-service python manage.py remind_unverified --dry-run --exclude-domain xosting.net
```

`deploy/tests/verify-e2e.sh` (11 checks) signs up with the local mailbox
`no-reply@xosting.net`. It reads the real e-mail from its Maildir, confirms, and cleans up.

## Themes across the sites

xosting.net, auth.xosting.net and my.xosting.net open in the light theme by default. A
visitor's choice is stored in the `xosting-theme` cookie on `.xosting.net`, so switching on
one site switches all of them. The admin panel is dark only.

## docs.xosting.net (customer guides)

Public guides in Uzbek, readable without signing in: getting started, payments, domains and
SSL, sites and PHP, Python 3.10-3.14 (terminal, venv/pip, Flask, Django, FastAPI, Telegram
bots), Node.js, databases, mail, terminal/SSH/cron, security and backups, help. Source and
tests live in their own repository: github.com/shamshodbekdev/docs-xosting.net
(`/var/www/docs-xosting.net` on this host). `doc.xosting.net` redirects here.

```bash
deploy/xostingctl docs-site   # build (node:22-alpine) + publish to /var/www/docs-xosting
deploy/xostingctl nginx       # installs conf.d/xosting-docs.conf.inc (placeholder until the cert exists)
```

* nginx: `deploy/nginx/xosting-docs.conf.inc`, static files only, GET/HEAD, strict CSP with
  Trusted Types, slashless URLs 301 to the slash form, `404.html`.
* TLS: certbot webroot, one ECDSA certificate for `docs.xosting.net` and `doc.xosting.net`;
  port 80 of both is in the shared ACME + redirect server.
* Plan and domain prices in the guides come from the billing API at build time: rebuild after
  changing prices.
* Alert bot: `https://docs.xosting.net/` and `docs.xosting.net:443` are monitored.
* Python facts the guides rely on (checked 2026-12-04 with a throwaway hosting account): every
  plan has `limit_python=on` (default 3.12) and shell access; `/opt/ispmanager/python3.1{0..4}`
  are visible inside CageFS with pip; a Python site gets `.venv`, PM2 (`pm2-<user>.service`,
  restarts on crash and boot) and `SOCKET` or `PORT`/`INSTANCE_HOST`; no C compiler, so
  packages must have wheels; SSH is key-only.

## @xosting_webhook_bot (Telegram version of bot.xosting.net)

`services/webhook-bot` (aiogram 3.34, webhook mode). Compose overlay
`infrastructure/docker-compose.webhook-bot.yml`, added by `deploy/xostingctl` when
`WEBHOOK_BOT_TOKEN` is set. Container `xosting-webhook-bot-1`, port `127.0.0.1:8095`.

```
Telegram ──POST──> nginx https://bot.xosting.net/tg/webhook (Telegram IP ranges only)
                     └─> 127.0.0.1:8095 webhook-bot (checks X-Telegram-Bot-Api-Secret-Token)
                           ├─ PostgreSQL webhook_bot_db (role webhook_bot_user)
                           └─ Redis DB 4 (FSM, 10-minute token sessions, rate limits)
alert bot ──> https://bot.xosting.net/tg/healthz (server's own IP only): 200, or 503 if
              PostgreSQL, Redis or our webhook (wrong URL, delivery errors, >100 pending) is bad
```

**.env** (never print it): `WEBHOOK_BOT_TOKEN`, `WEBHOOK_BOT_SECRET` (webhook secret header),
`WEBHOOK_BOT_ENC_KEY` (Fernet key for saved tokens: comma-separate a new key in front to rotate),
`WEBHOOK_BOT_DB_PASSWORD`, `WEBHOOK_BOT_OWNER_ID=6586600123` (owner: manages admins),
`WEBHOOK_BOT_ADMIN_IDS=8993053917` (seeded once; later changes are made in the panel), `WEBHOOK_BOT_PORT=8095`.
The encryption key exists only in .env: a database dump or backup alone reveals no token.
**Back the key up separately**; without it saved tokens cannot be decrypted (users just enter them again).

```bash
deploy/xostingctl webhook-bot-db                                   # create database + role (idempotent)
deploy/xostingctl compose build webhook-bot && deploy/xostingctl compose up -d --no-deps webhook-bot
deploy/xostingctl logs webhook-bot
curl -s https://bot.xosting.net/tg/healthz                         # {"ok": true, "postgres": true, ...}
deploy/tests/webhook-bot-tests.sh       # ruff + 62 tests (wizards, admin access, token deletion,
                                        # encryption, broadcast) on a throwaway database
deploy/tests/webhook-bot-live.sh        # live, through the real webhook, with /root/test-bot-token.txt
```

On start the bot sets its own webhook (`message`, `callback_query`, `my_chat_member`) and its
commands (`/start`, `/help`, `/lang`; `/panel` only in admins' chats).

**Users** (private chats only; the bot leaves groups and channels): language → menu (Set webhook,
Delete webhook, Bot info, Webhook info, My bots, Help, Language, links to bot.xosting.net and
xosting.net). Set webhook is a wizard: token → URL (HTTPS, ports 443/80/88/8443) → options
(drop_pending_updates, allowed_updates checklist with keep/default/custom, max_connections
presets, secret_token generate/own/none) → confirm → result. Delete asks for confirmation with a
drop_pending toggle. Info screens show every field, Tashkent time, highlighted errors with the
website's explanations (`app/site_texts.json`, exported from the site's `i18n.js`; the test script
fails if they drift) and a refresh button. One panel message per user is edited in place.

**Tokens**: every message containing anything token-shaped is deleted the moment it arrives,
before any other check (also from blocked or rate-limited users). Without "My bots" the token
lives only in Redis, encrypted, for a fixed 10 minutes. "My bots" is off by default; when on,
tokens are stored Fernet-encrypted in `saved_bots.token_enc` and shown only as `123…:••••abcd`;
turning it off deletes them. FSM data never contains a token. Logs pass through a formatter that
replaces anything token-shaped with `<token-redacted>` (tracebacks included); the error table
stores redacted text only. No admin screen or export reads `token_enc`.

**Limits**: per user 60 messages/minute and 15 per 5 seconds by default (panel → Settings);
button presses get three times that (a wizard is many taps) and a limited press always gets a
short "slow down" toast, never a silent spinner. Updates of one user are handled one at a time,
so fast taps cannot race on the wizard state. Admins are exempt.

A token is found anywhere in a message, so the whole @BotFather message can be pasted or
forwarded; a token sent from the menu selects that bot. `/cancel` leaves any step. Language is
chosen before the mandatory-subscription screen. Channels can be added by @username, ID, public
t.me link or a forwarded post. A custom welcome/promo text Telegram refuses (too long, broken HTML)
is sent as plain text instead of failing; promo is capped at 1000 characters. Stale button presses (bot restarted) are
tolerated instead of failing the action.

**Admin panel** (`/panel`; anyone else gets no reply at all; admin texts in Uzbek): statistics
(users today/7/30 days, active, operations by type, success/error rate), users (search by ID or
@username, view, block/unblock; admins cannot be blocked), broadcast (text/photo/video + URL
buttons `Text | https://…`, preview, confirm, live progress, cancel, ~25 msg/s with flood-wait
retries, delivered/blocked/failed report; one at a time, interrupted ones marked at restart),
mandatory subscription (off by default; the bot must be an admin of each channel), settings
(maintenance mode, welcome text per language, promo text, rate limits), error log (redacted),
CSV export of users (no tokens, formula-safe), admins (owner only).

Verified on 2026-12-03: 62/62 tests; live run through the real webhook as the owner's account
with @Sinov73bot 27/27 (every wizard step and the real effect at Telegram, edit-in-place,
encrypted session and saved tokens, admin screens, broadcast to the owner only, no errors, no
token-shaped string in the logs). The live script deletes its chat messages and restores
everything it changed. Alert bot: `xosting-webhook-bot-1` in `expected_containers`,
`https://bot.xosting.net/tg/healthz` in `https_urls`.

## Emergency alert bot

Telegram bot **@Danger_Warning_Robot**, code in [`deploy/alert-bot`](alert-bot). It runs
**on the host** as `xosting-alert.service` (Python 3.9 standard library only, no pip
packages, no Docker), so it keeps working, and reports, when Docker, MySQL or ISPmanager
are down. Messages are in Uzbek.

| | |
|---|---|
| Code (installed copy) | `/opt/xosting-alert` (from `deploy/alert-bot`, by `install.sh`) |
| Config | `/etc/xosting-alert/alert.conf` (600; template [`alert.conf.example`](alert-bot/alert.conf.example)); `install.sh` never overwrites it |
| Token | `/etc/xosting-alert/secret.env` (`BOT_TOKEN=`, 600). Never logged: a log filter redacts it |
| State | `/var/lib/xosting-alert/state.json` (alerts, baselines, outbox, mute, Telegram offset) |
| Logs | `/var/log/xosting-alert/bot.log` (rotated 5 × 5 MB); warnings also in `journalctl -u xosting-alert` |
| Install / update | `deploy/alert-bot/install.sh` (copies code, installs and restarts the unit) |
| Test message | `set -a; . /etc/xosting-alert/secret.env; set +a; python3 -I /opt/xosting-alert/run.py --test-alert` |
| Dry run of every check | same, with `--once` instead (prints findings, sends nothing) |
| Unit tests | `cd deploy/alert-bot/tests && python3 -I -m unittest discover -s .` |

**Recipients.** `6586600123` (owner: all alerts, all commands) and `8993053917`
(admin/support: all alerts, read-only commands). Messages from anyone else, and from
group chats, are ignored without a reply. **Each recipient must press Start in the bot
once**: Telegram does not let a bot write to someone who never opened its chat
("chat not found"). Until then the bot keeps their messages in an outbox and retries every
minute for 24 hours.

**Severity.** 🔴 critical is repeated every 30 minutes while it lasts; 🟡 warning is sent
once; ✅ a resolved message follows every alert that was sent. Flapping checks (HTTP,
units, containers, load, memory, LVE, Governor) must fail 2–3 checks in a row first. If a
check itself keeps failing (3 runs), a "Tekshiruv ishlamayapti" warning is sent instead of
false alerts or false recoveries. Events (🚨 security, 🔑 SSH logins, reboots, actions)
are one-off messages. A daily summary is sent at **09:00 Asia/Tashkent**.

**Checks.**

| Every | Check | Alert |
|---|---|---|
| 1 min | Disk and inodes of real filesystems | warning 80%, critical 90% |
| 1 min | RAM (used = total − available), 5-min load per CPU | 90/95%; load 2×/4× CPUs, 3 min in a row |
| 1 min | systemd units: nginx httpd mysqld postgresql pdns exim dovecot ihttpd (ISPmanager) db_governor fail2ban docker xosting | critical, 2 min in a row |
| 1 min | The 17 `xosting` containers: missing, not running, unhealthy (skipped while Docker itself is down) | critical, 2 min in a row |
| 1 min | HTTPS: xosting.net, auth., my., admin., api.xosting.net/healthz, panel `https://isp.xosting.net:1500` (strict TLS) | critical on status ≥ 500 or no answer, 2 min in a row |
| 1 min | Every successful SSH login (user, IP, method) from journald | event |
| 1 min | New UID 0 user; changed `authorized_keys` of root, UID-0 and wheel users (added/removed key fingerprints); changed `sshd_config` / `sshd_config.d` (with `sshd -t` result) | 🚨 event |
| 1 min | `f2b-sshd` iptables chain missing → `systemctl restart fail2ban` (at most every 10 min), report whether it came back | event; critical if not restored |
| 1 min | Exim queue size / growth | warning 100, critical 500; warning on +50 in 10 min |
| 1 min | MySQL Governor restrictions (`dbctl list-restricted`) | warning per account |
| 5 min | Disk quotas: enabled on `/`, permanent in the default boot entry, accounts ≥ 90% of their quota | critical if off; warning if not permanent / near quota |
| 5 min | Accounts with ≥ 100 LVE faults in the last hour, 3 checks in a row | warning |
| 5 min | Newest backup in `/var/backups/xosting` older than 26 h; last `xosting-backup.service` run failed | critical |
| 1 h | TLS certificates: xosting.net, www, auth., my., admin., api., panel `isp.xosting.net:1500`, mail `isp.xosting.net` 993, 995, 465, 587 (STARTTLS): expiry, trust | **critical under 10 days left**, warning under 14; untrusted: warning |
| 1 h | Server IP on DNS blacklists | warning per list |
| 6 h | ISPmanager license expiry (`licctl info ispmgr`), CloudLinux license (`cldetect --check-license`, token renewal), xosting.net expiry (RDAP) | warning < 14 d, critical < 3 d |

Notes on the checks:

* **Reboots.** On shutdown the bot records a clean stop only when systemd is shutting the
  whole system down. A new boot without that marker (power loss, kernel panic, provider
  reset) is reported as an unexpected reboot; both kinds report whether disk quotas came up.
* **Certificates.** The same rule for web, panel and mail: under 10 days left is
  critical (repeated every 30 minutes), under 14 days a warning. The panel is checked by
  name; its ~7-day IP certificate (bare-IP access only) is not monitored, since it would
  always be under 10 days.
* **Mail certificates** are checked as `isp.xosting.net`: `xosting.net` has no MX record
  yet, and Exim chooses its certificate by SNI name.
* **Blacklists.** Each list is first asked for its test entry (`127.0.0.2`) and skipped if
  it does not answer: the server resolves through 8.8.8.8, and Spamhaus refuses public
  resolvers, so `zen.spamhaus.org` is currently skipped. Seven other lists are used.
* **CloudLinux** shows no expiry date (its license token is reissued daily), so the bot
  alerts when the license check fails or the token stops being renewed.

**Commands.**

| Command | Who | |
|---|---|---|
| `/status` | both | uptime, load, RAM, disk, active alerts, mute |
| `/disk` | both | filesystems, inodes, largest customer quotas |
| `/services` | both | units and containers |
| `/top` | both | top processes by CPU and RAM |
| `/bans` | both | fail2ban jails and banned IPs |
| `/mailq` | both | Exim queue: size, frozen, oldest, top recipient domains |
| `/backup` | both | newest backup, age, size, last result, next run |
| `/mute 30m` · `2h` · `1d` · `off` | owner | holds check alerts (max 7 days); alerts still active when it ends are sent then. SSH logins, security events and reboots are never muted |
| `/restart <unit>` | owner | the only write action: units from `restart_whitelist` (nginx httpd exim dovecot fail2ban pdns ihttpd db_governor xosting mysqld postgresql), after an inline "Ha" button pressed by the same owner within 2 minutes; the result goes to both recipients |

Commands older than 5 minutes (sent while the bot was down) are ignored.

**healthchecks.io.** Create a check with period 1 minute and grace about 5 minutes, put
its ping URL into `healthchecks_url` in `alert.conf`, then `systemctl restart
xosting-alert`. The bot pings it after every check cycle (`/fail` if a cycle crashed), so
healthchecks.io alerts you when the whole server, its network or the bot is gone.

## Verification at install time (2026-12-02)

* `deploy/tests/e2e-smoke.sh`: **36/36 checks passed**, twice (before and after switching
  mail to Exim). Covered: front-ends over HTTPS, HTTP to HTTPS redirect, CORS allow/deny,
  register, Secure+HttpOnly refresh cookie, login and a wrong password, dashboard session
  restore and 8 dashboard API calls, deposit with receipt, customer blocked from approving
  and from admin sign-in, admin lists the deposit, downloads the receipt and approves it,
  balance credited exactly once, logout revokes the session. Test data deleted afterwards.
* Hosting: a Start account ordered through `POST /api/v1/hosting/accounts` was created in
  ISPmanager with LVE `SPEED 10 / PMEM 256M / EP 10 / NPROC 50 / IO 1024` and CageFS. Its
  vhost (`listen 82.23.250.213:80`) coexisted with the platform's config. The preset's
  database limit was enforced. Inside the account: PHP 8.4 LSAPI with MySQL, PostgreSQL
  (ISPmanager-created database), Python 3.10–3.14, Node.js 22 and a private Redis worked.
  Suspend, resume and terminate went through the platform API. The account was then removed.
* Plans (`deploy/tests/plans-e2e.sh`, 2026-12-02): **141/141**, three runs. For each of the
  four plans: ordered and paid through the API like my.xosting.net, provisioned from the
  billing event, preset/LVE/quotas equal to `plans.tsv`. Writes stopped by the disk quota
  at 5/15/40/100 GB. File creation stopped by the inode quota at 100k/250k/500k/1M.
  Suspend blocked panel login, resume restored it, and terminate removed user, LVE and
  quotas. express was refused. All test data deleted. The dashboard's Panel password
  button was also checked in a real browser (Chromium): the password it showed logged in
  to the panel.
* DNS: a customer domain was published to ISPmanager's PowerDNS by pdns-sync within one
  interval and removed again.
* Mail: verified STARTTLS (Let's Encrypt `isp.xosting.net`) and authenticated submission
  from the compose network; welcome email accepted by Exim.
* ISPmanager regression: bare IP, unknown host, phpMyAdmin, Roundcube and the panel
  (1500/1501) return the same responses as before the install.
* Backup + restore (`pg_dumpall` into a scratch container, single-database `pg_restore`),
  systemd stop/start of the whole stack, `certbot renew --dry-run`, TLS 1.0/1.1 refused.

The smoke test leaves an `e2e-<timestamp>@example.com` customer with a credited wallet.
Remove it afterwards: delete its rows (by `user_id`) from billing_db `billing_wallettransaction`,
`billing_deposit`, `billing_wallet`, then
`deploy/xostingctl compose exec auth-service python manage.py shell -c "from apps.accounts.models import User; User.objects.filter(email__startswith='e2e-', email__endswith='@example.com').delete()"`.

## Known issues

* Deleting an account **in the panel** (not through the platform) still blocks while MySQL
  Governor holds its queries in the account's LVE (`lvectl delete <uid>` waits). Run
  `mgrctl -m ispmgr xosting.release_mysql elid=<account>` first, as the platform's
  terminate does.
* Terminating a hosting account deletes the ISPmanager user and its site, but ISPmanager
  leaves the site's DNS zone behind. Remove it in the panel (DNS management) or with
  `mgrctl -m ispmgr domain.delete elid=<domain>`.
* **Changing plan** (dashboard "Upgrade") is not handled. A second hosting subscription for
  the same domain is paid, but hosting-service refuses it ("domain already hosted",
  `hosting.account.failed` to staff Telegram) and the account keeps its old preset.
  Change it in the panel (user → preset), then refund or credit the difference by hand.
* Suspending, resuming or terminating through the staff hosting API does not change the
  billing subscription. Terminating there leaves the subscription active, and it keeps
  renewing. Cancel the subscription in billing as well. admin.xosting.net has no hosting
  account screen yet: use the API (`/api/v1/hosting/accounts/{id}/suspend|resume`,
  `DELETE`).
* ISPmanager lists the compose bridge address 172.30.0.1 among the server's IPs. Do not
  assign it to users or sites (it exists only while Docker runs). Do not delete it in the
  panel either: that can remove the address from the bridge interface.
