"""Request middleware for our own Bot: Telegram errors that must never break a handler."""

from __future__ import annotations

import asyncio
import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery

log = logging.getLogger(__name__)
_STALE = ("query is too old", "query id is invalid")


class TolerantCallbackAnswers(BaseRequestMiddleware):
    """Answering a button press is a courtesy (it stops the spinner). If the press is too old
    (bot restarted, slow network) Telegram refuses the answer; the action itself must go on."""

    async def __call__(self, make_request, bot, method):
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as e:
            if isinstance(method, AnswerCallbackQuery) and any(s in str(e).lower() for s in _STALE):
                log.info("stale callback query answer ignored")
                return True
            raise


CONNECT_RETRIES = (0.3, 1.0, 2.5)


class RetryFailedConnections(BaseRequestMiddleware):
    """The path to api.telegram.org sometimes resets new connections ("Cannot connect to host
    ... Connection reset by peer"); without a retry the user's reply is silently lost. Only a
    failure to connect is retried: such a request never reached Telegram, so no duplicates."""

    async def __call__(self, make_request, bot, method):
        for delay in (*CONNECT_RETRIES, None):
            try:
                return await make_request(bot, method)
            except TelegramNetworkError as e:
                if delay is None or "cannot connect to host" not in str(e).lower():
                    raise
                log.info("%s: connection to Telegram failed, retrying in %ss", type(method).__name__, delay)
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")
