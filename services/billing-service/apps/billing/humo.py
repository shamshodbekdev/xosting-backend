"""HUMO auto-confirmation: turns @HUMOcardbot notifications into credited deposits.

The listener signs in to Telegram as the account that receives the HUMO bot's
notifications (via ``humo_auto_pay``), and records every incoming transfer on
our cards with :func:`apps.billing.wallet.record_card_transfer`, which credits
the pending deposit with the same card and exact amount.

Reliability:

* Recording is idempotent per bot message, so messages can be replayed safely.
* On startup the most recent bot messages are re-read, so transfers received
  while the listener was down are still credited.
* If a transfer cannot be recorded (e.g. the database is unavailable) the
  listener disconnects and exits with an error; the container restarts it and
  the startup backfill picks the message up again.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.utils import timezone
from humo_auto_pay import HumoAutoPay, Transaction, TransactionType, parse_message
from telethon.sessions import StringSession

from . import wallet
from .models import CardTransfer

logger = logging.getLogger(__name__)

# The bot prints operation times in Tashkent local time, without a zone.
BOT_TIMEZONE = ZoneInfo("Asia/Tashkent")


class ListenerNotConfigured(Exception):
    """Required HUMO_* settings are missing."""


class ListenerFailed(Exception):
    """A transfer could not be recorded; the process must restart and backfill."""


class _Credit(Protocol):
    amount: Decimal
    currency: str
    card_last4: str | None
    performed_at: datetime | None


def check_configuration() -> None:
    missing = [
        name
        for name in ("HUMO_CARDS", "HUMO_TG_API_ID", "HUMO_TG_API_HASH", "HUMO_TG_SESSION")
        if not getattr(settings, name)
    ]
    if missing:
        raise ListenerNotConfigured(f"Missing settings: {', '.join(missing)}")


def _local(value: datetime | None) -> datetime | None:
    if value is None or timezone.is_aware(value):
        return value
    return value.replace(tzinfo=BOT_TIMEZONE)


def _record_sync(
    credit: _Credit, *, message_id: int, received_at: datetime, raw_text: str
) -> CardTransfer | None:
    close_old_connections()  # long-running process: drop connections the DB closed
    try:
        return wallet.record_card_transfer(
            source=CardTransfer.Source.HUMO,
            message_id=message_id,
            amount=credit.amount,
            currency=credit.currency,
            card_last4=credit.card_last4 or "",
            performed_at=_local(credit.performed_at),
            received_at=received_at,
            raw_text=raw_text,
        )
    except IntegrityError:
        logger.info("humo message already recorded", extra={"message_id": message_id})
        return None


_record = sync_to_async(_record_sync, thread_sensitive=True)


class HumoListener:
    def __init__(self) -> None:
        check_configuration()
        self.cards = {card[-4:] for card in settings.HUMO_CARDS}
        self.humo = HumoAutoPay(
            settings.HUMO_TG_API_ID,
            settings.HUMO_TG_API_HASH,
            StringSession(settings.HUMO_TG_SESSION),
            cards=settings.HUMO_CARDS,
            bot_username=settings.HUMO_BOT_USERNAME,
        )
        self._failure: BaseException | None = None

    async def run(self) -> None:
        """Listen until Telegram disconnects; raise if a transfer could not be recorded."""
        await self.humo.start(self._on_payment, block=False)
        try:
            await self.backfill()
            await self.humo.client.run_until_disconnected()
        finally:
            await self.humo.stop()
        if self._failure is not None:
            raise ListenerFailed("A HUMO transfer could not be recorded") from self._failure

    async def backfill(self) -> int:
        """Re-read recent bot messages (oldest first) and record any missed credits."""
        limit = settings.HUMO_BACKFILL_MESSAGES
        if limit <= 0:
            return 0
        messages = [
            message
            async for message in self.humo.client.iter_messages(
                settings.HUMO_BOT_USERNAME, limit=limit
            )
        ]
        recorded = 0
        for message in reversed(messages):
            text = message.raw_text or ""
            parsed = parse_message(text)
            if (
                parsed is None
                or parsed.type is not TransactionType.CREDIT
                or parsed.card_last4 not in self.cards
            ):
                continue
            await _record(parsed, message_id=message.id, received_at=message.date, raw_text=text)
            recorded += 1
        logger.info("humo backfill finished", extra={"scanned": len(messages), "credits": recorded})
        return recorded

    async def _on_payment(self, transaction: Transaction) -> None:
        if transaction.message_id is None:
            logger.warning("humo payment without a message id ignored")
            return
        try:
            await _record(
                transaction,
                message_id=transaction.message_id,
                received_at=timezone.now(),
                raw_text=transaction.raw_text,
            )
        except Exception as exc:
            # humo_auto_pay swallows callback errors and marks the message as seen,
            # so stop here and let the restart + backfill retry it.
            logger.exception(
                "recording humo transfer failed; restarting",
                extra={"message_id": transaction.message_id},
            )
            self._failure = exc
            await self.humo.client.disconnect()
