"""Request middleware for our own Bot: Telegram errors that must never break a handler."""

from __future__ import annotations

import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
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
