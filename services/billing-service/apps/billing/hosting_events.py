"""hosting-service events that change billing.

    hosting.account.terminated   end the subscription now (staff terminated the account)
    hosting.account.provisioned  an order for the next free address (xs.xosting.net) learns
                                 the address it was given (xs12.xosting.net)

A Celery beat task reads the shared Redis stream through its own consumer group and
acknowledges an entry only after it was handled, so a failure is retried on the next run.
Handling is idempotent (at-least-once delivery).
"""

from __future__ import annotations

import logging

from django.conf import settings

from apps.core.redis import get_redis
from apps.notices.stream import decode

from . import services
from .models import Subscription

logger = logging.getLogger(__name__)

CONSUMER = "billing"
LOCK_KEY = "billing:hosting-events:lock"


def ensure_group(redis) -> None:
    try:  # "$": only events from now on
        redis.xgroup_create(
            settings.EVENTS_STREAM, settings.HOSTING_EVENTS_GROUP, id="$", mkstream=True
        )
    except Exception as exc:  # BUSYGROUP: already there
        if "BUSYGROUP" not in str(exc):
            raise


AUTO_ADDRESS = "xs.xosting.net"


def handle(evt: dict) -> None:
    payload = evt["payload"]
    subscription_id = payload.get("subscription_id")
    if not subscription_id:
        return
    if evt["type"] == "hosting.account.terminated":
        services.end_subscription(subscription_id, reason="hosting_terminated")
    elif evt["type"] == "hosting.account.provisioned" and payload.get("domain"):
        Subscription.objects.filter(pk=subscription_id, resource_ref=AUTO_ADDRESS).update(
            resource_ref=payload["domain"]
        )


def pump(*, batch: int = 100, max_batches: int = 20) -> int:
    redis = get_redis()
    if not redis.set(LOCK_KEY, "1", nx=True, ex=60):
        return 0
    handled = 0
    try:
        ensure_group(redis)
        for start in ("0", ">"):  # first entries read but not acknowledged (a crash)
            for _ in range(max_batches):
                response = redis.xreadgroup(
                    settings.HOSTING_EVENTS_GROUP,
                    CONSUMER,
                    {settings.EVENTS_STREAM: start},
                    count=batch,
                )
                entries = response[0][1] if response else []
                if not entries:
                    break
                for entry_id, fields in entries:
                    evt = decode(fields or {})
                    if evt["type"].startswith("hosting."):
                        try:
                            handle(evt)
                        except Exception:  # stays pending: retried next run, others go on
                            logger.exception("hosting event failed", extra={"event": evt["id"]})
                            continue
                        handled += 1
                    redis.xack(settings.EVENTS_STREAM, settings.HOSTING_EVENTS_GROUP, entry_id)
                if len(entries) < batch or start == "0":
                    break
        return handled
    finally:
        redis.delete(LOCK_KEY)
