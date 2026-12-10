"""billing-service settings. All configuration comes from the environment."""

from decimal import Decimal
from pathlib import Path

import dj_database_url
from celery.schedules import crontab
from xosting_shared.logger import django_logging_config

from .env import env, env_bool, env_int, env_json, env_list

BASE_DIR = Path(__file__).resolve().parent.parent
SERVICE_NAME = "billing-service"

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", ["*"] if DEBUG else [])
ENVIRONMENT = env("ENVIRONMENT", "development")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "apps.core",
    "apps.billing",
    "apps.payments",
    "apps.notices",
]

MIDDLEWARE = [
    "xosting_shared.logger.django.RequestContextMiddleware",
    "xosting_shared.metrics.django.PrometheusMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": dj_database_url.parse(
        env("DATABASE_URL"), conn_max_age=env_int("DB_CONN_MAX_AGE", 60), conn_health_checks=True
    )
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Tashkent"
USE_I18N = True
USE_TZ = True

# --- Django admin (payment providers, served behind the gateway) ---------------
STATIC_URL = "/api/v1/billing/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", [])

# --- REST framework: stateless JWT validation (tokens issued by auth-service) --
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTStatelessUserAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 25,
    "EXCEPTION_HANDLER": "apps.core.exceptions.exception_handler",
}

SIMPLE_JWT = {
    "ALGORITHM": "HS256",
    "SIGNING_KEY": env("JWT_SECRET"),
    "ISSUER": env("JWT_ISSUER", "xosting-auth"),
    "AUDIENCE": env("JWT_AUDIENCE", "xosting-api"),
    "USER_ID_CLAIM": "sub",
    "LEEWAY": 10,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "xosting.net Billing Service",
    "DESCRIPTION": "Plans, subscriptions, invoices and payments.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
}

# --- Redis / Celery --------------------------------------------------------------
REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")
EVENTS_STREAM = env("EVENTS_STREAM", "xosting.events")

CELERY_BROKER_URL = env("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TIME_LIMIT = 300
CELERY_TASK_SOFT_TIME_LIMIT = 240
CELERY_RESULT_EXPIRES = 3600
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BEAT_SCHEDULE = {
    "generate-renewal-invoices": {
        "task": "billing.generate_renewal_invoices",
        "schedule": crontab(minute=0, hour=3),
    },
    "process-overdue-invoices": {
        "task": "billing.process_overdue_invoices",
        "schedule": crontab(minute=15),
    },
    "expire-cancelled-subscriptions": {
        "task": "billing.expire_cancelled_subscriptions",
        "schedule": crontab(minute=30),
    },
    "expire-stale-topups": {
        "task": "billing.expire_stale_topups",
        "schedule": crontab(minute=45),
    },
    "sync-checkout-transactions": {
        "task": "payments.sync_checkout_transactions",
        "schedule": crontab(minute="*/5"),
    },
    "expire-card-transfer-deposits": {
        "task": "billing.expire_card_transfer_deposits",
        "schedule": crontab(minute="*/5"),
    },
    # hosting-service events (a terminated account ends its subscription at once)
    "pump-hosting-events": {
        "task": "billing.pump_hosting_events",
        "schedule": env_int("HOSTING_EVENTS_PUMP_SECONDS", 15),
        "options": {"expires": 60},
    },
    # free trials (services.grant_trial) are suspended within a minute of their end
    "end-trials": {
        "task": "billing.end_trials",
        "schedule": 60,
        "options": {"expires": 50},
    },
    "expire-unpaid-plan-changes": {
        "task": "billing.expire_unpaid_plan_changes",
        "schedule": crontab(minute=50),
    },
    # Business notices (@Xosting_Notice_bot): read new platform events every few seconds.
    "notices-pump-events": {
        "task": "notices.pump_events",
        "schedule": env_int("NOTICE_PUMP_SECONDS", 10),
        "options": {"expires": 60},
    },
    "notices-daily-summary": {
        "task": "notices.daily_summary",
        "schedule": crontab(minute=0, hour=env_int("NOTICE_SUMMARY_HOUR", 9)),
    },
}

# --- Billing policy ---------------------------------------------------------------
BILLING_CURRENCY = env("BILLING_CURRENCY", "UZS")
BILLING_INVOICE_DUE_DAYS = env_int("BILLING_INVOICE_DUE_DAYS", 3)
# Free trial a customer can start by themselves on their first hosting order (0 = off).
# One per account; TRIAL_DAILY_LIMIT caps how many start per day across all customers.
TRIAL_SELF_SERVICE_HOURS = env_int("TRIAL_SELF_SERVICE_HOURS", 24)
TRIAL_DAILY_LIMIT = env_int("TRIAL_DAILY_LIMIT", 30)
BILLING_RENEWAL_LEAD_DAYS = env_int("BILLING_RENEWAL_LEAD_DAYS", 7)
BILLING_SUSPEND_GRACE_DAYS = env_int("BILLING_SUSPEND_GRACE_DAYS", 5)

# --- Wallet (prepaid balance) -----------------------------------------------------
WALLET_MIN_DEPOSIT = Decimal(env("WALLET_MIN_DEPOSIT", "1000"))
WALLET_MAX_DEPOSIT = Decimal(env("WALLET_MAX_DEPOSIT", "50000000"))
WALLET_MAX_ADJUSTMENT = Decimal(env("WALLET_MAX_ADJUSTMENT", "50000000"))
WALLET_RECEIPT_MAX_BYTES = env_int("WALLET_RECEIPT_MAX_MB", 5) * 1024 * 1024
# Online top-ups go through the provider matching the chosen method; when that
# provider is disabled, this aggregator (CHECKOUT.UZ) is used instead.
WALLET_FALLBACK_PROVIDER = env("WALLET_FALLBACK_PROVIDER", "checkout")
# Deposit methods customers may use (Deposit.Method values), in display order. An
# online method is offered only while its provider (or the fallback) is active.
# Yearly price of a domain by TLD (UZS): registration, transfer and renewal. The same
# TLD_PRICES variable prices availability answers in domain-service, so what a customer
# is quoted is what the invoice says.
DOMAIN_TLD_PRICES = {
    str(tld).lower().lstrip("."): Decimal(str(price))
    for tld, price in env_json(
        "TLD_PRICES",
        {"com": "165000", "net": "185000", "org": "175000", "io": "520000"},
    ).items()
}

WALLET_DEPOSIT_METHODS = env_list("WALLET_DEPOSIT_METHODS", ["checkout", "humo"])

# --- HUMO auto-confirmation (humo_auto_pay) -----------------------------------------
# Receiving HUMO cards (full numbers, comma-separated). When set, HUMO deposits
# without a receipt get a unique amount and are confirmed automatically by the
# ``run_humo_listener`` process, which reads @HUMOcardbot notifications.
HUMO_CARDS = ["".join(ch for ch in card if ch.isdigit()) for card in env_list("HUMO_CARDS", [])]
HUMO_CARD_HOLDER = env("HUMO_CARD_HOLDER", "")
# How long the customer has to send the exact amount, and how much longer a late
# notification is still accepted before the deposit is expired.
HUMO_DEPOSIT_TTL_MINUTES = env_int("HUMO_DEPOSIT_TTL_MINUTES", 30)
HUMO_MATCH_GRACE_MINUTES = env_int("HUMO_MATCH_GRACE_MINUTES", 30)
# Upper bound of the so'm added to the requested amount to make it unique per card.
HUMO_AMOUNT_SUFFIX_MAX = env_int("HUMO_AMOUNT_SUFFIX_MAX", 999)
# Telegram user-account credentials for the listener (https://my.telegram.org).
HUMO_TG_API_ID = env_int("HUMO_TG_API_ID", 0)
HUMO_TG_API_HASH = env("HUMO_TG_API_HASH", "")
# Telethon StringSession, created once with ``python manage.py humo_login``.
HUMO_TG_SESSION = env("HUMO_TG_SESSION", "")
HUMO_BOT_USERNAME = env("HUMO_BOT_USERNAME", "@HUMOcardbot")
# Recent bot messages re-read on startup, so payments received while the
# listener was down are still credited (already-seen messages are ignored).
HUMO_BACKFILL_MESSAGES = env_int("HUMO_BACKFILL_MESSAGES", 100)

# --- Payment providers ------------------------------------------------------------
# Where providers send the customer after paying (``?invoice=<number>`` is appended).
PAYMENTS_RETURN_URL = env("PAYMENTS_RETURN_URL", "https://xosting.net/billing/invoices")
# Public origin of the API gateway; used to build provider webhook URLs.
PAYMENTS_PUBLIC_BASE_URL = env("PAYMENTS_PUBLIC_BASE_URL", "https://api.xosting.net")

LOGGING = django_logging_config(SERVICE_NAME, env("LOG_LEVEL", "INFO"))

# --- Business notices (Telegram @Xosting_Notice_bot) ------------------------------
# Staff notifications about registrations, payments, tickets, orders and admin
# security. Disabled while the token is empty. The token goes to the worker only.
NOTICE_BOT_TOKEN = env("NOTICE_BOT_TOKEN", "")
NOTICE_CHAT_IDS = env_list("NOTICE_CHAT_IDS", ["8993053917", "6586600123"])
NOTICE_ADMIN_URL = env("NOTICE_ADMIN_URL", "https://admin.xosting.net")
NOTICE_TELEGRAM_API = env("NOTICE_TELEGRAM_API", "https://api.telegram.org")
NOTICE_LARGE_DEPOSIT = Decimal(env("NOTICE_LARGE_DEPOSIT", "1000000"))
NOTICE_CONSUMER_GROUP = env("NOTICE_CONSUMER_GROUP", "billing-notices")
NOTICE_HTTP_TIMEOUT = env_int("NOTICE_HTTP_TIMEOUT", 15)
AUTH_SERVICE_URL = env("AUTH_SERVICE_URL", "http://auth-service:8000")
SUPPORT_SERVICE_URL = env("SUPPORT_SERVICE_URL", "http://support-service:8000")
HOSTING_SERVICE_URL = env("HOSTING_SERVICE_URL", "http://hosting-service:8000")
PLAN_CHANGE_HTTP_TIMEOUT = env_int("PLAN_CHANGE_HTTP_TIMEOUT", 30)
HOSTING_EVENTS_GROUP = env("HOSTING_EVENTS_GROUP", "billing-hosting")
INTERNAL_API_TOKEN = env("INTERNAL_API_TOKEN", "")
