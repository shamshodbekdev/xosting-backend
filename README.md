# xosting.net — Backend Platform

[![CI](https://github.com/shamshodbekdev/xosting-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/shamshodbekdev/xosting-backend/actions/workflows/ci.yml)

A polyglot microservices backend for **xosting.net**, a web-hosting and domain provider:
customer accounts, billing and subscriptions, ISPmanager-backed hosting, domain and DNS
management, real-time support chat, and email/Telegram notifications.

| | |
|---|---|
| **Languages** | Python 3.12 (Django 6, FastAPI), Go 1.26 |
| **Data** | PostgreSQL 17 (one database per service), Redis 7 (Streams, Pub/Sub, Celery broker, rate limits, cache) |
| **Runtime** | Docker (multi-stage, non-root, distroless for Go), Kubernetes (kustomize) |
| **Observability** | Structured JSON logs, Prometheus RED metrics, OpenTelemetry tracing |
| **Quality** | 130+ automated tests (Django suites also on PostgreSQL in CI), ruff/gofmt/go vet, CI on every push |

---

## Contents

- [Architecture](#architecture)
- [Services](#services)
- [Payment providers](#payment-providers)
- [HUMO auto-confirmation](#humo-auto-confirmation)
- [Event catalogue](#event-catalogue)
- [Repository layout](#repository-layout)
- [Run locally (Docker Compose)](#run-locally-docker-compose)
- [API tour](#api-tour)
- [Testing](#testing)
- [Deploy to a single host (production)](#deploy-to-a-single-host-production)
- [Deploy to Kubernetes](#deploy-to-kubernetes)
- [Configuration](#configuration)
- [Observability](#observability)
- [Security model](#security-model)
- [Design decisions](#design-decisions)
- [Roadmap](#roadmap)

---

## Architecture

```mermaid
flowchart LR
    client([Web / mobile clients])
    ingress[Ingress NGINX<br/>TLS via cert-manager]
    gw[api-gateway<br/><i>Go</i><br/>JWT · rate limit · CORS · WS proxy]

    subgraph apis[Resource services]
        auth[auth-service<br/><i>Django + DRF + SimpleJWT</i>]
        billing[billing-service<br/><i>Django + DRF</i>]
        hosting[hosting-service<br/><i>FastAPI</i>]
        domain[domain-service<br/><i>FastAPI</i>]
        support[support-service<br/><i>FastAPI + WebSocket</i>]
    end

    worker[billing-worker / billing-beat<br/><i>Celery</i>]
    notify[notification-service<br/><i>Go</i>]

    pg[(PostgreSQL<br/>auth_db · billing_db · hosting_db<br/>domain_db · support_db)]
    redis[(Redis<br/>Streams · Pub/Sub · broker)]

    isp[[ISPmanager 6 API]]
    rdap[[RDAP registries]]
    smtp[[SMTP]]
    tg[[Telegram Bot API]]

    client --> ingress --> gw
    gw --> auth & billing & hosting & domain & support
    gw -. rate-limit counters .-> redis

    auth & billing & hosting & domain & support --> pg
    billing <--> worker
    worker --> redis

    auth & billing & hosting & domain & support -- "XADD xosting.events" --> redis
    support <-- "PUBLISH / SUBSCRIBE support:ticket:*" --> redis
    redis -- "XREADGROUP" --> notify
    notify -- "GET /internal/v1/users/{id}/contact" --> auth

    hosting --> isp
    domain --> rdap
    notify --> smtp & tg
```

**Communication styles**

| Style | Used for | Technology |
|---|---|---|
| Synchronous request/response | Client → gateway → service | HTTP/JSON, WebSocket |
| Asynchronous domain events | "Something happened" fan-out (invoice paid, ticket replied…) | Redis Streams + consumer groups (at-least-once, replayable) |
| Real-time fan-out | Live ticket chat across replicas | Redis Pub/Sub |
| Background jobs | Renewals, dunning, expiry | Celery + Celery beat |
| Service-to-service lookup | Notification recipient resolution | Internal HTTP API guarded by `X-Internal-Token` |

### Request flow

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as api-gateway
    participant R as Redis
    participant S as billing-service
    C->>G: POST /api/v1/billing/subscriptions (Bearer JWT)
    G->>G: verify signature, exp, iss, aud, token_type
    G->>R: EVAL rate-limit script (user:<id>)
    G->>S: proxy + X-Request-ID, X-User-ID, X-Forwarded-*
    S->>S: re-validate JWT (defence in depth)
    S->>S: transaction: subscription + invoice
    S-->>R: on commit: XADD invoice.created
    S-->>G: 201 Created
    G-->>C: 201 Created (X-Request-ID, X-RateLimit-*)
```

## Services

| Service | Stack | Port | Responsibility |
|---|---|---|---|
| [`api-gateway`](services/api-gateway) | Go `net/http` + `httputil.ReverseProxy` | 8080 | Single public entry point: routing, JWT validation, Redis rate limiting (per user / per IP, strict on credential endpoints), CORS, security headers, request IDs, WebSocket proxying, trusted-proxy aware client IPs. |
| [`auth-service`](services/auth-service) | Django 6 · DRF · SimpleJWT | 8000 | Users (UUID, email login, roles), registration, JWT issue/refresh/rotation/blacklist, logout, profile, password change with global session revocation, Django admin, internal contact API. |
| [`billing-service`](services/billing-service) | Django 6 · DRF · Celery | 8000 | Plan catalogue, subscriptions, invoices with gap-free numbering, idempotent payments, renewal invoicing, dunning (overdue → past due → suspended), expiry of cancelled subscriptions. Online payments through **CHECKOUT.UZ, Click, Payme, Paynet and Uzum Bank**, each switchable in the Django admin. |
| [`hosting-service`](services/hosting-service) | FastAPI · SQLAlchemy 2 (async) · Alembic | 8000 | Shared-hosting accounts provisioned on **ISPmanager 6** (user + web domain), suspend/resume/terminate, panel password reset. Idempotent provisioning workflow. |
| [`domain-service`](services/domain-service) | FastAPI · SQLAlchemy 2 (async) · Alembic | 8000 | TLD price list, availability via **RDAP** (cached), registration requests, nameservers, DNS zone records with RFC validation (A, AAAA, CNAME, MX, TXT, NS, SRV, CAA; CNAME exclusivity). |
| [`support-service`](services/support-service) | FastAPI · WebSocket · Redis Pub/Sub | 8000 | Helpdesk tickets and conversations; live chat over WebSocket that works across any number of replicas. |
| [`notification-service`](services/notification-service) | Go · go-redis | 8090 | Consumes `xosting.events` via a consumer group; renders templates; delivers email (SMTP, STARTTLS/TLS) and Telegram; per-channel de-duplication, retries, dead-letter stream. |

Shared libraries live in [`shared/`](shared) — one directory that is **both** a Python
package (`xosting_shared`) and a Go module, so every language follows the same
conventions:

| Package | Python | Go |
|---|---|---|
| `shared/logger` | JSON formatter, Django & ASGI request-context middleware | `log/slog` JSON handler with request/trace IDs |
| `shared/metrics` | Prometheus RED middleware (Django & ASGI), multiprocess-aware | Prometheus RED middleware, hijack-safe status recorder |
| `shared/tracing` | Opt-in OpenTelemetry (OTLP/HTTP) for Django & FastAPI | Opt-in OpenTelemetry tracer provider, `otelhttp` helpers |
| `shared/security` | JWT validation + FastAPI dependencies | — (gateway has its own validator) |
| `shared/events` | Redis Streams event publisher (sync & async) | — (consumer lives in notification-service) |
| `shared/fastapi_kit` | Error envelope, probes, observability wiring | — |

## Payment providers

The `payments` app of billing-service (`services/billing-service/apps/payments`)
accepts online payments in UZS. Every provider credits invoices through the same
idempotent `record_payment`. The idempotency key is `<provider>:<provider transaction id>`,
so a repeated or replayed callback can never pay an invoice twice. The customer-facing
reference is always the **invoice number** (`INV-2026-000123`).

| Provider | Protocol | Authentication | Amount unit | Webhook |
|---|---|---|---|---|
| CHECKOUT.UZ | REST v2 (`create_payment`, `status_payment`) | `Authorization: Bearer <api_key>` outbound; secret `?token=` on the webhook | so'm | `POST /api/v1/payments/webhook/checkout/` |
| Click | SHOP API, Prepare (`action=0`) / Complete (`action=1`) | MD5 `sign_string` | so'm | `POST /api/v1/payments/webhook/click/` |
| Payme | Merchant API, JSON-RPC 2.0 | HTTP Basic `Paycom:<key>` | tiyin | `POST /api/v1/payments/webhook/payme/` |
| Paynet | Provider web service, SOAP 1.1 | `username` / `password` in the request | tiyin (configurable) | `POST /api/v1/payments/webhook/paynet/` |
| Uzum Bank | Merchant API (`check`, `create`, `confirm`, `reverse`, `status`) | HTTP Basic + `serviceId` | tiyin | `POST /api/v1/payments/webhook/uzum/<operation>/` |

**Customer API (via the gateway)**

```bash
# Methods the customer can choose (only enabled providers are listed)
curl -s localhost:8080/api/v1/payments/providers/

# Start paying an invoice: returns payment_url (CHECKOUT.UZ, Click, Payme) or,
# for Paynet / Uzum (paid inside their apps), the account number to enter.
curl -s -X POST localhost:8080/api/v1/payments/checkout/ -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"invoice_id": "<uuid>", "provider": "payme"}'
```

**Enabling a provider.** Open the billing admin at `/api/v1/billing/admin/`
(`make superuser SERVICE=billing-service`) and go to **Payment Providers**. A row for
each provider is created automatically by `migrate`, and every provider starts
**disabled**. Paste the credentials into *config* (JSON) and switch *Is active* on,
either in the list or with the bulk *Enable/Disable selected providers* actions. A
provider cannot be enabled while required keys are missing. A disabled provider's
webhook answers **HTTP 403**. Each provider's page shows the exact webhook URL to
register with that provider.

| Provider | `config` keys (required in **bold**) |
|---|---|
| CHECKOUT.UZ | **`api_key`**, **`webhook_token`** (random secret), `webhook_url`, `base_url`, `expire_seconds` |
| Click | **`service_id`**, **`merchant_id`**, **`secret_key`**, `merchant_user_id` |
| Payme | **`merchant_id`**, **`secret_key`**, `account_field` (default `order_id`), `login` (default `Paycom`), `test_mode` |
| Paynet | **`username`**, **`password`**, `service_id`, `account_param` (default `account`), `amount_unit` (`tiyin` / `sum`) |
| Uzum Bank | **`service_id`**, **`login`**, **`password`**, `account_field` (default `account`) |

**Behaviour worth knowing**

- **CHECKOUT.UZ webhooks are not signed.** The webhook is therefore only a trigger:
  it must carry the secret `webhook_token`, and the status and amount are re-read
  from `status_payment` before the invoice is credited. CHECKOUT.UZ does not retry
  webhooks, so Celery beat runs `payments.sync_checkout_transactions` every 5 minutes
  to reconcile pending payments.
- **Payme**: transactions expire after 12 hours (cancelled with reason 4). Only one
  pending transaction per invoice is allowed (`-31051`). `ChangePassword` rotates the
  stored key.
- **Refunds are manual.** Once an invoice is credited the service may already be
  provisioned, so automated cancellation of a *completed* payment is refused
  (Payme `-31007`, Paynet `77`, Uzum `10007`). Staff handle these refunds. Pending
  (unpaid) transactions can always be cancelled.
- Every attempt is stored as a `Transaction` with the raw provider payloads. They
  are visible read-only in the admin.
- Error and status codes for Paynet and Uzum follow their published merchant
  protocols as implemented by the community integrations. Check them against
  your contract's specification and sandbox before going live.

## HUMO auto-confirmation

Customers can top up their balance by plain HUMO card-to-card transfer without
uploading a receipt. Incoming transfers are detected with
[humo_auto_pay](https://github.com/shamshodbekdev/humo_auto_pay), which reads the
notifications @HUMOcardbot sends to the Telegram account linked to our cards. There is
no webhook: the bot's message carries only the amount and the last four card digits.

1. `POST /api/v1/billing/deposits` with `{"method": "humo", "amount": 100000}` and no
   receipt creates a pending deposit with a **unique amount** on one of `HUMO_CARDS`
   (e.g. `100347.00`). The response's `transfer` object holds the card number, the exact
   amount and `expires_at`.
2. `billing-humo-listener` (`python manage.py run_humo_listener`) records every credit
   notification once as a `CardTransfer` (unique per bot message) and credits the pending
   deposit with the same card and amount (`deposit.approved` event).
3. Transfers that match nothing (wrong amount, too late, unknown deposit) are stored as
   `unmatched` for staff. Staff can still approve or reject a pending auto deposit like a
   manual one. Celery beat expires unpaid ones `HUMO_MATCH_GRACE_MINUTES` after
   `expires_at`.

**Admin switch.** Django admin → *Billing → HUMO Auto Pay settings*
(`/api/v1/billing/admin/billing/humoautopaysettings/`) turns auto-confirmation on or off
without a restart and shows the effective state, the masked receiving cards and whether
listener credentials are present. Auto-confirmation is active only when `HUMO_CARDS` is
set **and** the switch is on. When it is off, HUMO top-ups require a receipt again;
deposits already waiting for a transfer are still credited when it arrives. Received
transfers are listed read-only under *Card transfers*. The dashboard reads the current
state from `GET /api/v1/billing/deposits/options` (`humo_auto_confirm`), so no rebuild is
needed.

Reliability: on startup the listener re-reads the last `HUMO_BACKFILL_MESSAGES` bot
messages, so transfers received while it was down are still credited. If a transfer
cannot be recorded, it exits and is restarted. Processing is idempotent, so replays are
harmless.

Setup:

```bash
# 1. In .env: HUMO_CARDS, HUMO_CARD_HOLDER, HUMO_TG_API_ID, HUMO_TG_API_HASH
#    (api_id/api_hash from https://my.telegram.org -> API development tools)
# 2. Sign in once and copy the printed session string into HUMO_TG_SESSION
docker compose -f infrastructure/docker-compose.yml run --rm billing-service python manage.py humo_login
# 3. Start the listener
docker compose -f infrastructure/docker-compose.yml --profile humo up -d billing-humo-listener
# 4. Make sure "HUMO Auto Pay enabled" is ticked in the billing Django admin (default: on)
```

The session string grants full access to that Telegram account; store it like a
password. Automating a user account is subject to Telegram's Terms of Service, so use
a dedicated account for the receiving cards.

## Event catalogue

All events share one envelope (`id`, `type`, `source`, `occurred_at`, `user_id`, `payload`)
and are appended to the `xosting.events` stream. Events are published **after** the
database transaction commits.

| Event | Producer | Notification |
|---|---|---|
| `user.registered` | auth | Welcome email |
| `user.password_changed` | auth | Security alert (email + Telegram) |
| `invoice.created` / `invoice.paid` / `invoice.overdue` | billing | Email + Telegram |
| `subscription.activated` / `.renewed` / `.reactivated` / `.cancelled` / `.expired` | billing | — (consumed by future automation) |
| `subscription.suspended` | billing | Email + Telegram |
| `hosting.account.provisioned` | hosting | Email + Telegram with panel details |
| `hosting.account.failed` | hosting | Staff Telegram alert |
| `hosting.account.suspended` / `.active` / `.terminated`, `hosting.password_reset` | hosting | — |
| `domain.registration_requested` | domain | Staff Telegram alert |
| `domain.registered` | domain | Email + Telegram |
| `support.ticket.created` | support | Staff Telegram alert |
| `support.ticket.replied` | support | Email + Telegram to the customer |

## Repository layout

```
xosting-backend/
├── services/
│   ├── api-gateway/            Go: cmd/, internal/{auth,config,gateway,middleware,proxy,ratelimit}
│   ├── auth-service/           Django: config/, apps/{accounts,core}
│   ├── billing-service/        Django + Celery: config/, apps/{billing,core}
│   ├── hosting-service/        FastAPI: app/, migrations/ (Alembic), tests/
│   ├── domain-service/         FastAPI: app/, migrations/, tests/
│   ├── support-service/        FastAPI: app/ (REST + WebSocket), migrations/, tests/
│   └── notification-service/   Go: cmd/, internal/{channels,contacts,dispatcher,events,templates}
├── shared/                     Python package + Go module: logger, metrics, tracing, security, events
├── infrastructure/
│   ├── docker/                 One multi-stage Dockerfile per service (+ postgres init script)
│   ├── k8s/                    Kustomize base: Deployments, Services, Ingress, ConfigMap,
│   │                           Secret generator, StatefulSets, Jobs, HPA, PDB, NetworkPolicies
│   ├── observability/          Prometheus scrape config
│   └── docker-compose.yml      Full local stack
├── .github/workflows/ci.yml    Lint + test matrix, manifest validation, image publishing
├── Makefile                    up · down · migrate · test · build · deploy-k8s · …
├── .env.example                Every environment variable, documented
└── go.work                     Go workspace for the gateway, notifier and shared module
```

## Run locally (Docker Compose)

**Prerequisites:** Docker 24+ with Compose v2, GNU Make.

```bash
git clone https://github.com/shamshodbekdev/xosting-backend.git
cd xosting-backend

make env        # creates .env from .env.example (safe dev defaults)
make up         # builds and starts the whole stack
make migrate    # runs Django + Alembic migrations, seeds the plan catalogue
make superuser  # optional: Django admin at http://localhost:8080/api/v1/auth/admin/
```

| URL | What |
|---|---|
| http://localhost:8080 | API gateway (the only public port) |
| http://localhost:8080/api/v1/auth/docs/ | auth-service Swagger UI |
| http://localhost:8080/api/v1/billing/docs/ | billing-service Swagger UI |
| http://localhost:8080/api/v1/hosting/docs | hosting-service Swagger UI |
| http://localhost:8080/api/v1/domains/docs | domain-service Swagger UI |
| http://localhost:8080/api/v1/support/docs | support-service Swagger UI |
| http://localhost:8025 | Mailpit: every email the platform sends |

Other useful targets: `make logs SERVICE=billing-worker`, `make ps`, `make down`,
`make clean` (also deletes volumes), `make up-observability` (adds Prometheus and Jaeger).

**Without `make`** (e.g. a fresh WSL distribution), run the same steps directly:

```bash
cp -n .env.example .env
docker compose -f infrastructure/docker-compose.yml --env-file .env up -d --build
C="docker compose -f infrastructure/docker-compose.yml --env-file .env exec -T"
$C auth-service python manage.py migrate --noinput
$C billing-service python manage.py migrate --noinput && $C billing-service python manage.py seed_plans
for s in hosting-service domain-service support-service; do $C $s alembic upgrade head; done
```

Health: `curl http://localhost:8080/healthz` (liveness) and `/readyz` (checks Redis).

The front-ends run next to the stack and talk to the gateway (`NEXT_PUBLIC_API_URL=http://localhost:8080`),
which already allows their origins in `CORS_ALLOWED_ORIGINS`:

| App | Repository | Dev server |
|---|---|---|
| Sign-in / registration | [auth-xosting](https://github.com/shamshodbekdev/auth-xosting) | http://localhost:3002 |
| Admin panel | [admin-xosting](https://github.com/shamshodbekdev/admin-xosting) | http://localhost:3003 |
| Customer dashboard | [my-xosting](https://github.com/shamshodbekdev/my-xosting) | http://localhost:3004 |

Create the first Super Admin for the admin panel with
`$C auth-service python manage.py createsuperuser` (role `admin`).

**Small machines / WSL 2.** The full stack needs about 2 GB of RAM on top of the
front-end dev servers. On hosts with less (WSL 2 defaults to half the host's memory),
set `WEB_CONCURRENCY=1`, `CELERY_CONCURRENCY=1` and `GUNICORN_TIMEOUT=180` in `.env`, or
give WSL more memory in `%UserProfile%\.wslconfig` (`[wsl2]` → `memory=8GB`). If image
builds fail with `error getting credentials` (Docker Desktop's credential helper timing
out under WSL), build with a config that has no `credsStore`, since public images need none:
`mkdir -p /tmp/dockercfg && echo '{}' > /tmp/dockercfg/config.json && DOCKER_CONFIG=/tmp/dockercfg docker compose ... build`.

> **ISPmanager in development:** `hosting-service` talks to the panel set in
> `ISPMANAGER_URL`. Without a reachable panel, accounts move to `failed` with a
> descriptive `last_error` (which is the intended behaviour). Point it at a test panel to provision for real.

## API tour

```bash
API=http://localhost:8080

# 1. Register (returns the user and a token pair)
curl -s $API/api/v1/auth/register -H 'Content-Type: application/json' \
  -d '{"email":"aziz@example.com","password":"Sup3r-Secret-Pass","first_name":"Aziz"}'

# 2. Log in
TOKEN=$(curl -s $API/api/v1/auth/token -H 'Content-Type: application/json' \
  -d '{"email":"aziz@example.com","password":"Sup3r-Secret-Pass"}' | jq -r .access)

# 3. Public catalogue and domain search
curl -s "$API/api/v1/billing/plans?service_type=hosting"
curl -s "$API/api/v1/domains/availability?name=mening-saytim.uz"

# 4. Subscribe to a plan: creates a pending subscription and an invoice
curl -s $API/api/v1/billing/subscriptions -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"plan_code":"hosting-start"}'

# 5. Open a support ticket, then chat live over WebSocket
curl -s $API/api/v1/support/tickets -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"subject":"SSL question","department":"technical","body":"Hi!"}'
# websocat "ws://localhost:8080/ws/support/tickets/<ticket_id>?access_token=$TOKEN"
#   -> {"type":"message","body":"Hello from the socket"}
```

Errors use the same envelope in every service, Python or Go:

```json
{"error": {"code": "validation_error", "message": "Request validation failed.", "details": {...}},
 "request_id": "6f1c0e7d9a2b4c1e8f3a5b7c9d0e1f2a"}
```

## Testing

```bash
make test                       # every service, inside Docker (Dockerfile "test" stage)
make test SERVICE=api-gateway   # a single service
make lint                       # local ruff + gofmt + go vet (needs local toolchains)
```

Each Dockerfile has a `test` stage that runs the linters and the test suite against the
exact dependency set of the production image, so `make test` needs nothing but Docker,
and CI runs the same thing.

The Django suites use in-memory SQLite for speed, which ignores row locks. CI therefore
runs auth-service and billing-service a second time against PostgreSQL 17. Locally, point
`DATABASE_URL` at the compose database (the test runner creates and drops its own
`test_*` database):

```bash
docker run --rm --network xosting_backend -e DATABASE_URL=postgres://postgres:<POSTGRES_PASSWORD>@postgres:5432/ci \
  $(docker build -q --target test -f infrastructure/docker/billing-service.Dockerfile .) pytest -q
```

| Service | Highlights of what is covered |
|---|---|
| auth | registration + event emission, duplicate/weak passwords, JWT claims, logout blacklisting, password change revokes sessions, throttling (and fail-open on cache outage), internal API auth, probes |
| billing | catalogue, ownership isolation, idempotent payments, wrong amount / double pay, activation, renewal generation (idempotent), dunning to suspension, expiry, sequential invoice numbers; payment providers: CHECKOUT.UZ (status re-check, token, reconciliation), Click signatures and Prepare/Complete, Payme JSON-RPC state machine and timeouts, Paynet SOAP (incl. XML entity attacks), Uzum operations, 403 for disabled providers, admin toggles |
| hosting | provisioning against a fake ISPmanager, error mapping, duplicate domains, staff-only lifecycle, password reset, credentials never sent in the URL |
| domain | RDAP available/taken/unknown, caching, IDN names, registration flow, privacy, nameserver and DNS-record validation, CNAME exclusivity |
| support | conversation status machine, privacy, customer permissions, WebSocket auth close codes, cross-channel fan-out through Pub/Sub |
| notification | consumer ack/retry/dead-letter (miniredis), per-channel de-duplication, staff routing, templates, SMTP MIME encoding, Telegram errors do not leak the token |
| gateway | routing table, identity header injection and anti-spoofing, auth policy (missing/garbage/expired/refresh tokens), 404 for `/internal`, rate limiting and fail-open, CORS, WebSocket tunnelling, trusted-proxy IP resolution |

## Deploy to a single host (production)

xosting.net runs on one CloudLinux 9 server next to ISPmanager 6, with Docker Compose (base
file plus `infrastructure/docker-compose.prod.yml` and, on ISPmanager hosts,
`infrastructure/docker-compose.ispmanager.yml`), ISPmanager's nginx with Let's Encrypt
(certbot, webroot), and ISPmanager's PowerDNS for ns1/ns2.xosting.net. [`deploy/README.md`](deploy/README.md) is the operations guide: layout,
`deploy/xostingctl`, TLS, nameservers and the domain-service -> PowerDNS sync, security
settings, backups and restore.

## Deploy to Kubernetes

The manifests in [`infrastructure/k8s`](infrastructure/k8s) form a kustomize base:

- `Namespace` with the **restricted** Pod Security Standard enforced
- `Deployment` + `Service` per service; separate Celery `billing-worker` and singleton `billing-beat`
- `StatefulSet`s for PostgreSQL and Redis (swap for managed services in production)
- `Job`s for database migrations, run before rollouts
- `ConfigMap` for configuration; `Secret` generated from a git-ignored `secrets.env`
- `Ingress` (ingress-nginx + cert-manager TLS, WebSocket timeouts)
- `HorizontalPodAutoscaler`s, `PodDisruptionBudget`s, default-deny `NetworkPolicy`s
- Startup, readiness and liveness probes, resource requests and limits, read-only root filesystems,
  dropped capabilities, non-root UIDs, `preStop` drain hooks, topology spread

**Cluster prerequisites:** ingress-nginx, cert-manager with a `letsencrypt-prod`
ClusterIssuer, metrics-server, and a default StorageClass.

```bash
# 1. Build and push images (or let CI publish them to GHCR, see "Container images" below)
make push TAG=v1.0.0

# 2. Provide secrets (never committed)
cp infrastructure/k8s/secrets.env.example infrastructure/k8s/secrets.env
$EDITOR infrastructure/k8s/secrets.env

# 3. Deploy: migration Jobs → wait → rolling updates → wait for rollouts
make deploy-k8s TAG=v1.0.0

make k8s-status        # inspect workloads
make k8s-render        # print the fully rendered manifests
```

**Container images.** The `publish images` CI job pushes every service to
`ghcr.io/shamshodbekdev/xosting-<service>` on pushes to `main`. It is opt-in: set the
repository variable `PUBLISH_IMAGES` to `true` (Settings → Secrets and variables →
Actions → Variables) once the GHCR packages grant this repository write access.

The pipeline is GitOps-ready: `kubectl kustomize infrastructure/k8s` output can be
handed to Argo CD or Flux unchanged.

## Configuration

Every variable is documented in [`.env.example`](.env.example) (Compose) and
[`infrastructure/k8s/configmap.yaml`](infrastructure/k8s/configmap.yaml) /
[`secrets.env.example`](infrastructure/k8s/secrets.env.example) (Kubernetes).
Services follow the twelve-factor model: they read configuration only from the
environment and fail fast on startup if a required value is missing.

## Observability

- **Logs:** one JSON object per line from every service, with `service`, `request_id`
  and, when tracing is enabled, `trace_id`/`span_id`. The gateway generates
  `X-Request-ID` and every hop propagates it, so a single request can be followed
  across all services.
- **Metrics:** `/metrics` on every service with the same metric names in both languages
  (`http_requests_total`, `http_request_duration_seconds`, `http_requests_in_progress`)
  plus domain metrics: `events_processed_total`, `notifications_sent_total`,
  `gateway_rate_limited_total`, `gateway_auth_failures_total`,
  `support_websocket_connections_active`. Route labels are path *templates*, which keeps cardinality bounded.
- **Tracing:** set `OTEL_EXPORTER_OTLP_ENDPOINT` to export OpenTelemetry spans
  (W3C trace context is propagated by the gateway). `make up-observability`
  starts Jaeger at http://localhost:16686 and Prometheus at http://localhost:9090.
- **Probes:** `/healthz` (liveness) and `/readyz` (checks PostgreSQL/Redis) everywhere.

## Security model

- **Edge authentication, plus checks in every service.** The gateway validates JWTs
  (signature, `exp`, `iss`, `aud`, `token_type=access`) and every service validates
  them again, so a misrouted request is still rejected.
- **No identity spoofing:** inbound `X-User-*` headers are stripped at the gateway.
- **Short-lived access tokens** (15 min) with rotating refresh tokens and blacklisting;
  changing a password revokes every session.
- **Brute-force protection:** strict per-IP limits on login/registration at the gateway,
  plus DRF throttles in auth-service. The limiter fails open, so a Redis outage cannot take
  the API down.
- **Client IPs** come from `X-Forwarded-For` only when the request arrives through a
  configured trusted proxy CIDR.
- **Internal endpoints** (`/internal/*`) are never routed publicly and require a shared token
  compared in constant time.
- **Secrets stay out of URLs and logs:** ISPmanager credentials go in POST bodies,
  WebSocket `access_token` query parameters are redacted in access logs, and Telegram errors never
  include the bot token.
- **Containers:** non-root, read-only root filesystem, all capabilities dropped,
  seccomp `RuntimeDefault`, distroless images for Go.
- **Network:** default-deny ingress `NetworkPolicy`; only the gateway is reachable from the ingress controller.

## Design decisions

| Decision | Why |
|---|---|
| **Database per service** | Services own their data and schema, can migrate independently, and cannot couple through tables. |
| **Redis Streams for events** (not Pub/Sub) | Consumer groups give at-least-once delivery, replay, horizontal scaling of consumers and a dead-letter path. Pub/Sub is used only for ephemeral chat fan-out. |
| **Events published on commit** | `transaction.on_commit` / post-commit publishing means consumers never see events for rolled-back data. |
| **Idempotency everywhere** | Payments require an `Idempotency-Key`; renewal invoices are unique per period (DB constraint); provisioning treats "already exists" as success; notifications are de-duplicated per event and channel. |
| **Gateway on Go `net/http`** instead of Kong or Fiber | Native WebSocket upgrade support in `httputil.ReverseProxy`, zero framework lock-in, and full control over auth, rate limiting and observability in under 1,000 lines of tested code. |
| **Async SQLAlchemy 2 + Alembic** for FastAPI services | Non-blocking I/O for services that call external APIs (ISPmanager, RDAP) and hold WebSockets. |
| **Django for auth and billing** | Mature ORM transactions and row locking, admin back-office, and a DRF/SimpleJWT ecosystem suited to identity and money. |
| **Test stage in every Dockerfile** | CI and developers run the same command against the same dependencies as production. |

## Project status

Verified end to end on the local Docker Compose stack (2026-11-30) with all three
front-ends, through the gateway exactly as the browser apps call it:

| Flow | Result |
|---|---|
| CORS preflight from xosting.net, auth./my./admin.xosting.net and localhost:3000/3002/3003/3004 | allowed with credentials; other origins get no CORS headers |
| Register → login → HttpOnly session cookie → dashboard restores the session by refresh | ✅ |
| JWT issued by auth-service accepted by billing, hosting, domain and support; garbage/missing tokens → 401 at the gateway | ✅ |
| Dashboard overview data (wallet, invoices, subscriptions, hosting, domains, plans) | ✅ |
| Deposit with receipt → admin sees it, opens the receipt, approves → balance credited | ✅ |
| Customer cannot approve deposits (403) or sign in to the admin panel (403) | ✅ |
| Admin panel lists: customers, plans, orders, invoices, wallets, tickets | ✅ |
| Order a hosting plan → pay from balance → subscription active | ✅ |
| Staff creates the hosting account → provisioning runs | ✅ (ends `failed` with a placeholder ISPmanager, as documented) |
| Support ticket → live chat over `/ws/support/tickets/{id}` via the gateway → staff sees the message | ✅ |
| HUMO Auto Pay on PostgreSQL: unique amount, bot message parsed and matched, wallet credited once, admin switch | ✅ |
| Logout revokes the session | ✅ |

Test suites on the same day: auth 27, billing 103 (also on PostgreSQL), hosting 12,
domain 12, support 6, plus `go vet` and `go test` for api-gateway and
notification-service. All pass. The three front-ends pass `eslint` and `tsc --noEmit`
and produce complete `next build` output.

### Known issues and limitations

- **ISPmanager** is a placeholder in `.env.example`; hosting accounts end in `failed`
  until `ISPMANAGER_URL` points at a real or test panel. Provisioning is triggered by
  staff (`POST /api/v1/hosting/accounts`), not yet by `subscription.activated`.
- **Payment providers** are seeded disabled; enable and configure them in the billing
  Django admin. Online top-ups cannot complete locally without provider credentials.
- **HUMO Auto Pay** needs `HUMO_CARDS`, Telegram API credentials and a session string,
  and the `humo` compose profile. It was verified with recorded @HUMOcardbot messages,
  not against live Telegram.
- The gateway's own health endpoints are `/healthz` and `/readyz` (port 8080); there is
  no `/health`.
- Front-end dev servers alongside the full stack need roughly 4 GB of RAM in WSL 2. With
  less, the first page compile can take longer than 10 minutes.
- `next/font/google` downloads Inter at build time; builds fail with
  `Failed to fetch Inter from Google Fonts` if the network to Google is unreliable.
  Retrying works.
- The first request to a cold Python service can exceed the gateway's 30s upstream
  timeout on very slow hosts (504); later requests are fast.

## Roadmap

This is **Phase 1**: the platform scaffold with working core domain logic. Planned next:

- Automated refunds for completed provider payments (currently handled by staff)
- Registrar integration (EPP / reseller API) to complete `domain.registration_requested`
- Event-driven provisioning: `subscription.activated` → hosting account; `subscription.suspended` → panel suspension
- Transactional outbox for guaranteed event delivery
- RS256 + JWKS endpoint so verifiers hold only public keys
- Helm chart / Argo CD application, Grafana dashboards and alert rules

---

*Built with Django, FastAPI, Go, PostgreSQL, Redis, Celery, Docker and Kubernetes.*
