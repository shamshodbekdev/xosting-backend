"""Reads platform events for the business notices.

A Celery beat task (``notices.pump_events``, every few seconds) reads the shared
Redis stream through its own consumer group, queues one ``notices.deliver_event``
Celery task per relevant event and only then acknowledges the entry. If queueing
fails the entry stays pending and is read again on the next run, so nothing is lost;
duplicate deliveries are filtered in ``tasks.send_notice``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

from django.conf import settings

from apps.core.redis import get_redis

from .render import RENDERERS

logger = logging.getLogger(__name__)

CONSUMER = "pump"
LOCK_KEY = "notices:pump:lock"


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value or "")


def decode(fields: dict) -> dict:
    data = {_text(k): _text(v) for k, v in fields.items()}
    try:
        payload = json.loads(data.get("payload") or "{}")
    except ValueError:
        payload = {}
    return {
        "id": data.get("id", ""),
        "type": data.get("type", ""),
        "source": data.get("source", ""),
        "occurred_at": data.get("occurred_at", ""),
        "user_id": data.get("user_id") or None,
        "payload": payload if isinstance(payload, dict) else {},
    }


def ensure_group(redis) -> None:
    try:
        # "$": start with events published from now on, never replay the history.
        redis.xgroup_create(
            settings.EVENTS_STREAM, settings.NOTICE_CONSUMER_GROUP, id="$", mkstream=True
        )
    except Exception as exc:  # redis.ResponseError BUSYGROUP: already there
        if "BUSYGROUP" not in str(exc):
            raise


def pump(enqueue: Callable[[dict], None], *, batch: int = 100, max_batches: int = 20) -> int:
    """Queue relevant events; returns how many were queued."""
    redis = get_redis()
    if not redis.set(LOCK_KEY, "1", nx=True, ex=60):
        return 0  # another pump is running
    try:
        ensure_group(redis)
        queued = 0
        # first what this consumer read but did not acknowledge (a crash mid-run)
        for start in ("0", ">"):
            for _ in range(max_batches):
                response = redis.xreadgroup(
                    settings.NOTICE_CONSUMER_GROUP,
                    CONSUMER,
                    {settings.EVENTS_STREAM: start},
                    count=batch,
                )
                entries = response[0][1] if response else []
                if not entries:
                    break
                for entry_id, fields in entries:
                    evt = decode(fields or {})
                    if evt["id"] and evt["type"] in RENDERERS:
                        enqueue(evt)  # raises -> entry stays pending, retried next run
                        queued += 1
                    redis.xack(settings.EVENTS_STREAM, settings.NOTICE_CONSUMER_GROUP, entry_id)
                if len(entries) < batch:
                    break
        return queued
    finally:
        redis.delete(LOCK_KEY)
