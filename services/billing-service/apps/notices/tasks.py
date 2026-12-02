"""Celery tasks of the business notices: pump -> deliver (render) -> send (per chat)."""

from __future__ import annotations

import logging
from datetime import date, timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.core.redis import get_redis

from . import render, stream, summary, telegram
from .customers import LookupFailed

logger = logging.getLogger(__name__)

SENT_TTL = 7 * 24 * 3600  # a part delivered once is never sent again within a week
SENDING_TTL = 120  # claim while sending; a crashed worker frees it for the retry


def enabled() -> bool:
    return bool(settings.NOTICE_BOT_TOKEN and settings.NOTICE_CHAT_IDS)


@shared_task(name="notices.pump_events", ignore_result=True)
def pump_events() -> int:
    if not enabled():
        return 0  # no consumer group either: nothing piles up before the bot is set up
    return stream.pump(lambda evt: deliver_event.delay(evt))


@shared_task(
    name="notices.deliver_event",
    bind=True,
    ignore_result=True,
    autoretry_for=(LookupFailed, Exception),
    retry_backoff=15,
    retry_backoff_max=900,
    retry_jitter=True,
    max_retries=8,
)
def deliver_event(self, evt: dict) -> int:
    """Render one event and fan it out to every recipient."""
    text = render.render(evt)
    if not text:
        return 0
    fan_out(text, key=f"evt:{evt['id']}")
    logger.info("notice queued", extra={"event_type": evt["type"], "event_id": evt["id"]})
    return len(settings.NOTICE_CHAT_IDS)


def fan_out(text: str, *, key: str) -> None:
    parts = telegram.split_message(text)
    for chat_id in settings.NOTICE_CHAT_IDS:
        send_notice.delay(chat_id, parts, f"{key}:{chat_id}")


@shared_task(
    name="notices.send_notice",
    bind=True,
    ignore_result=True,
    max_retries=12,
    acks_late=True,
)
def send_notice(self, chat_id: str, parts: list[str], key: str) -> int:
    """Send the parts of one notice to one chat, each at most once."""
    redis = get_redis()
    sent = 0
    for index, part in enumerate(parts):
        part_key = f"notices:sent:{key}:{index}"
        if not redis.set(part_key, "sending", nx=True, ex=SENDING_TTL):
            continue  # already delivered (or being delivered right now)
        try:
            telegram.send_message(chat_id, part)
        except telegram.PermanentError as exc:
            redis.set(part_key, "failed", ex=SENT_TTL)
            logger.error(
                "notice rejected by Telegram",
                extra={"chat_id": chat_id, "key": key, "reason": str(exc)},
            )
            continue
        except (telegram.TransientError, telegram.NotConfigured) as exc:
            redis.delete(part_key)
            retry_after = getattr(exc, "retry_after", None)
            countdown = retry_after or min(900, 10 * 2**self.request.retries)
            logger.warning(
                "notice delivery failed; will retry",
                extra={"chat_id": chat_id, "key": key, "reason": str(exc), "in": countdown},
            )
            raise self.retry(exc=exc, countdown=countdown) from None
        except Exception:
            redis.delete(part_key)
            raise
        redis.set(part_key, "sent", ex=SENT_TTL)
        sent += 1
    return sent


@shared_task(
    name="notices.daily_summary",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=60,
    max_retries=5,
)
def daily_summary(day: str | None = None) -> bool:
    if not enabled():
        return False
    target = (
        date.fromisoformat(day)
        if day
        else (timezone.now().astimezone(summary.TASHKENT) - timedelta(days=1)).date()
    )
    text = summary.render(summary.collect(target))
    fan_out(text, key=f"summary:{target.isoformat()}")
    return True
