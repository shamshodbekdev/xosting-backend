# Production deployment — single host (AlmaLinux 9)

How xosting.net runs on `151.245.92.92`: what is installed, where things live,
and how to operate, update, back up and restore it.

## Layout

```
/var/www/
├── xosting-backend/   this repo: API services, compose files, deploy/ (this directory)
├── xosting-v2/        landing page           -> https://xosting.net (www redirects)
├── auth-xosting/      sign-in / registration -> https://auth.xosting.net
├── my-xosting/        customer dashboard     -> https://my.xosting.net
└── admin-xosting/     admin panel            -> https://admin.xosting.net
```

```
Internet ──443──> nginx (host, TLS, rate limits, security headers)
                    ├─ xosting.net        -> 127.0.0.1:3000 landing
                    ├─ auth.xosting.net   -> 127.0.0.1:3002 auth-web
                    ├─ admin.xosting.net  -> 127.0.0.1:3003 admin-web
                    ├─ my.xosting.net     -> 127.0.0.1:3004 my-web
                    └─ api.xosting.net    -> 127.0.0.1:8080 api-gateway (REST + /ws/)
                                               └─ auth / billing (+worker, beat) / hosting /
                                                  domain / support / notification services
                                                  PostgreSQL 17, Redis 7, Mailpit
Internet ──53───> PowerDNS (ns1-ns4.xosting.net)  <── pdns-sync <── domain_db
```

Everything except nginx runs in **one Docker Compose project** (`xosting`) built from
`infrastructure/docker-compose.yml` + `infrastructure/docker-compose.prod.yml`.
Public ports: 22 (SSH), 53 (DNS), 80/443 (nginx). Every HTTP service binds to 127.0.0.1.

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
| Reinstall nginx config | `deploy/xostingctl nginx` |
| End-to-end check | `ADMIN_EMAIL=… ADMIN_PASSWORD=… deploy/tests/e2e-smoke.sh` (creates an `e2e-*@example.com` customer, see below) |
| Anything else | `deploy/xostingctl compose <docker compose args>` |

`xosting.service` (systemd) starts the stack at boot; containers also use
`restart: unless-stopped`.

## Configuration

* **`/var/www/xosting-backend/.env`** (mode 600, git-ignored) holds every secret and
  setting, generated at install time. It is included in the nightly backup.
* `NEXT_PUBLIC_*` values in `.env` are compiled into the front-ends: after changing
  them run `deploy/xostingctl build-frontends`.
* The first platform admin is `admin@xosting.net`; its initial password is in
  `/root/xosting-admin-credentials.txt` (root only). Change it, then delete the file.

### Still to configure before taking real customers

| Item | Where | Today |
|---|---|---|
| Receiving cards for manual top-ups | `NEXT_PUBLIC_MANUAL_CARDS` in `.env`, then `build-frontends` | The dashboard shows the app's **placeholder** cards |
| TON wallet | `NEXT_PUBLIC_TON_WALLET` | **Placeholder** address |
| Outgoing email | `SMTP_HOST/PORT/TLS_MODE/USERNAME/PASSWORD` | Mail goes to Mailpit (`ssh -L 8025:127.0.0.1:8025`, http://localhost:8025) |
| ISPmanager panel | `ISPMANAGER_URL/USERNAME/PASSWORD`, `NEXT_PUBLIC_PANEL_URL` | Placeholder: hosting accounts end in `failed` |
| Payment providers | billing Django admin `https://api.xosting.net/api/v1/billing/admin/` | All disabled |
| HUMO auto-confirm, Telegram | `HUMO_*`, `TELEGRAM_*` (see main README) | Off |

After editing `.env`: `deploy/xostingctl up`.

## TLS

Let's Encrypt certificates (webroot `/var/www/letsencrypt`, account
`shamshodbekdev@gmail.com`): `xosting.net` (+www), `auth.`, `my.`, `admin.`,
`api.xosting.net`. `certbot-renew.timer` renews them; the deploy hook
`/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh` reloads nginx.
Check with `certbot certificates`.

nginx config lives in `deploy/nginx/` and is installed to `/etc/nginx/conf.d/xosting.conf`,
`/etc/nginx/conf.d/xosting-api.conf.inc` and `/etc/nginx/snippets/xosting-*.conf`.
TLS 1.2/1.3 only, HSTS, OCSP stapling, per-IP request/connection limits, unknown hosts
and bare-IP requests closed with 444, `/metrics` not exposed.

## Nameservers (ns1-ns4.xosting.net)

* **PowerDNS Authoritative 5.0** (container `pdns`, SQLite in volume `xosting_pdns-data`)
  answers on `151.245.92.92:53` UDP/TCP. Authoritative only: recursion refused, AXFR
  disabled, version hidden. HTTP API on `127.0.0.1:8081` (key `PDNS_API_KEY`).
* **pdns-sync** (`python -m app.pdns_sync`, domain-service image) reconciles every
  30 s: each domain in `active` or `pending_registration` gets a zone with NS
  ns1-ns4 and the customer's records from domain_db; zones of removed, suspended,
  expired or cancelled domains are deleted. It only touches zones it created
  (PowerDNS `account = xosting-domain-service`).
* The platform zone `xosting.net` is loaded by `deploy/pdns/bootstrap-xosting-zone.sh`
  and is never touched by the sync.

**DNS records required at the registrar's DNS (Spaceship)** for customer domains to resolve:

```
ns1.xosting.net  A  151.245.92.92
ns2.xosting.net  A  151.245.92.92
ns3.xosting.net  A  151.245.92.92
ns4.xosting.net  A  151.245.92.92
```

Glue records are needed only if xosting.net itself is delegated to ns1-ns4.
All four names point to one server, so there is **no DNS redundancy**: if this host
is down, customer domains stop resolving. Registries such as .uz may require
nameservers on different IPs/networks; add secondary servers before relying on this.

Check: `dig @151.245.92.92 <customer-domain> SOA`.

## Security

| Layer | Setting |
|---|---|
| firewalld | public zone: ssh, http, https, dns (cockpit removed). Docker-published ports bypass firewalld, which is why every HTTP port is bound to 127.0.0.1 |
| SSH | `/etc/ssh/sshd_config.d/10-xosting-hardening.conf`: MaxAuthTries 3, no X11/agent/TCP forwarding, idle timeout. **Password and root login are still enabled** because no SSH key was installed. Once `/root/.ssh/authorized_keys` (or `/home/deploy/.ssh/authorized_keys`) holds your key, add `PasswordAuthentication no` and `PermitRootLogin prohibit-password` to that file and `systemctl reload sshd` |
| fail2ban | `/etc/fail2ban/jail.local`: sshd, nginx-http-auth, nginx-botsearch, nginx-limit-req; incremental bans up to 1 week (`fail2ban-client status sshd`). The administrator's SSH IP is in `ignoreip` |
| Updates | `dnf-automatic.timer` installs security updates daily |
| Users | `deploy` (wheel, docker) for key-based logins; password locked |
| Containers | Services run as non-root; front-ends and pdns-sync have read-only root filesystems, `no-new-privileges`, all capabilities dropped |
| Docker logs | json-file, 20 MB x 5 per container (`/etc/docker/daemon.json`) |
| SELinux | Permissive (as installed). `httpd_can_network_connect` is on, so nginx would keep working if switched to Enforcing |

## Backups

`xosting-backup.timer` runs `deploy/backup/xosting-backup.sh` every night at 03:15
(`systemctl list-timers xosting-backup.timer`). Each run writes
`/var/backups/xosting/<UTC timestamp>/` (mode 700) and keeps 14 days:

| File | Content |
|---|---|
| `postgres-all.sql.gz` | `pg_dumpall`: roles + all five databases (deposit receipts are stored in billing_db) |
| `<db>.dump` | per-database `pg_dump -Fc` for selective restore |
| `redis.rdb` | Redis snapshot (event stream, Celery queues) |
| `pdns.sqlite3` | PowerDNS zones |
| `config.tar.gz` | `.env`, nginx, Let's Encrypt, fail2ban, sshd drop-ins |
| `SHA256SUMS` | integrity check: `sha256sum -c SHA256SUMS` |

**Backups are on the same disk as the data.** Copy them off the host, e.g. a nightly
`rsync -a /var/backups/xosting/ backup@other-host:xosting/` or an object-storage sync.

### Restore

```bash
cd /var/www/xosting-backend; B=/var/backups/xosting/<timestamp>
deploy/xostingctl compose stop                      # stop writers
deploy/xostingctl compose up -d postgres redis pdns
# One database (e.g. billing), replacing its contents:
deploy/xostingctl compose exec -T postgres pg_restore -U postgres -d billing_db --clean --if-exists < $B/billing_db.dump
# Or everything, on an empty postgres volume:
#   docker volume rm xosting_postgres-data; deploy/xostingctl compose up -d postgres
#   gunzip -c $B/postgres-all.sql.gz | deploy/xostingctl compose exec -T postgres psql -U postgres -d postgres
# PowerDNS zones:
docker cp $B/pdns.sqlite3 "$(deploy/xostingctl compose ps -q pdns)":/var/lib/powerdns/pdns.sqlite3
deploy/xostingctl compose restart pdns
deploy/xostingctl start
```

Restoring `pg_dumpall` into a scratch `postgres:17-alpine` container was verified at
install time (all five databases and the admin account came back, and `pg_restore` of a
single database worked).

## Verification at install time (2026-12-01)

* `deploy/tests/e2e-smoke.sh`: **36/36 checks passed**. Covered: front-ends over HTTPS,
  HTTP to HTTPS redirect, CORS allow/deny, register, Secure+HttpOnly refresh cookie, login
  and a wrong password, dashboard session restore and 8 dashboard API calls, deposit
  with receipt, customer blocked from approving and from admin sign-in, admin lists the
  deposit, downloads the receipt and approves it, balance credited exactly once,
  logout revokes the session. The test customers and their wallet data were then deleted.
* DNS: a customer domain with A/CNAME/MX/TXT records was published by pdns-sync within
  one interval; record removal and domain removal propagated; test data deleted.
* Backup + restore, systemd stop/start of the whole stack, TLS protocol checks
  (TLS 1.0/1.1 refused), public port scan (22, 53, 80, 443 only).

The smoke test leaves an `e2e-<timestamp>@example.com` customer with a credited wallet.
Remove it afterwards: delete its rows (by `user_id`) from billing_db `billing_wallettransaction`,
`billing_deposit`, `billing_wallet`, then
`deploy/xostingctl compose exec auth-service python manage.py shell -c "from apps.accounts.models import User; User.objects.filter(email__startswith='e2e-', email__endswith='@example.com').delete()"`.
