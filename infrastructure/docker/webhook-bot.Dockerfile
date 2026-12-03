# syntax=docker/dockerfile:1.7
# webhook-bot (@xosting_webhook_bot, aiogram 3) — build context: repository root.
#   docker build -f infrastructure/docker/webhook-bot.Dockerfile .               # runtime image
#   docker build -f infrastructure/docker/webhook-bot.Dockerfile --target test . # lint (tests need Postgres:
#                                                                                #  deploy/tests/webhook-bot-tests.sh)
ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH
WORKDIR /app

FROM base AS builder
RUN python -m venv $VIRTUAL_ENV
COPY services/webhook-bot/requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install -r /tmp/requirements.txt

FROM builder AS test
COPY services/webhook-bot/requirements-dev.txt /tmp/requirements-dev.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install -r /tmp/requirements-dev.txt
COPY services/webhook-bot/ /app/
RUN ruff check . && ruff format --check .
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS runtime
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=root:root services/webhook-bot/app /app/app
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=8)"]
CMD ["python", "-m", "app.main"]
