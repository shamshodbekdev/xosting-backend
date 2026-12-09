"""The gate every update passes through, in this order:

1. non-private chats: ignored (the bot leaves groups and channels it is added to)
2. a message containing anything token-shaped is deleted at once, before any other check
   (so a rate-limited or blocked user's token is still removed)
3. users blocked by an admin: silence
4. per-user rate limit + burst limit (admins exempt): one warning a minute, then silence
5. maintenance mode (admins exempt)
6. mandatory channel subscription, if enabled (admins exempt)
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from .config import Config
from .crypto import TokenCipher
from .db import DB
from .redact import contains_token
from .store import Store
from .texts import t
from .tgapi import TelegramClient
from .ui import B, kb, safe_delete

log = logging.getLogger(__name__)


@dataclass
class Deps:
    cfg: Config
    db: DB
    store: Store
    tg: TelegramClient
    cipher: TokenCipher
    bot_id: int

    async def is_admin(self, uid: int) -> bool:
        return uid == self.cfg.owner_id or uid in await self.db.admin_ids()

    def is_owner(self, uid: int) -> bool:
        return uid == self.cfg.owner_id


SUB_OK = {"creator", "administrator", "member"}


async def check_subscriptions(bot: Bot, deps: Deps, uid: int) -> list[Any]:
    """Channels the user has not joined (empty when the check is off or they joined all)."""
    s = await deps.db.settings()
    if not s.get("channels_required"):
        return []
    channels = await deps.db.channels()
    if not channels or await deps.store.is_sub_cached(uid):
        return []
    missing = []
    for ch in channels:
        try:
            m = await bot.get_chat_member(ch["chat_id"], uid)
            ok = m.status in SUB_OK or (m.status == "restricted" and getattr(m, "is_member", False))
        except TelegramAPIError as e:
            # the bot lost access to the channel: do not lock users out because of it
            log.warning("subscription check for %s failed: %s", ch["chat_id"], e)
            await deps.db.log_error("subscription", f"channel {ch['chat_id']}: {e}")
            ok = True
        if not ok:
            missing.append(ch)
    if not missing:
        await deps.store.cache_sub(uid)
    return missing


def subscribe_kb(lang: str, missing: list[Any]):
    rows = []
    for ch in missing:
        url = f"https://t.me/{ch['username']}" if ch["username"] else ch["invite_link"]
        if url:
            rows.append([B(text=f"📢 {ch['title'] or ch['username']}", url=url)])
    rows.append([B(text=t(lang, "subscribe.check"), callback_data="sub:check")])
    return kb(*rows)


class Gate(BaseMiddleware):
    def __init__(self, deps: Deps):
        self.deps = deps
        # One update at a time per user: updates are handled in background tasks, and two fast
        # button presses must not read and write the same wizard state at once.
        self._locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

    def _lock(self, uid: int) -> asyncio.Lock:
        lock = self._locks.get(uid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[uid] = lock
        return lock

    async def __call__(
        self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: Update, data: dict[str, Any]
    ) -> Any:
        bot: Bot = data["bot"]
        chat = data.get("event_chat")
        user = data.get("event_from_user")

        # 1. private chats only
        if event.my_chat_member is not None:
            if chat and chat.type != "private":
                if event.my_chat_member.new_chat_member.status in ("member", "administrator"):
                    try:
                        await bot.leave_chat(chat.id)
                    except TelegramAPIError:
                        pass
                return None
            return await handler(event, data)  # private block/unblock bookkeeping
        if chat is None or chat.type != "private" or user is None or user.is_bot:
            return None
        log.info("update %s from %s: %s", event.update_id, user.id, _describe(event))

        # 2. tokens never stay in the chat: deleted at once, before waiting for the user's lock
        msg: Message | None = event.message
        if msg is not None and (contains_token(msg.text) or contains_token(msg.caption)):
            deleted = await safe_delete(bot, chat.id, msg.message_id)
            data["token_message_deleted"] = deleted
            if not deleted:
                log.warning("could not delete a token message (user %s)", user.id)

        async with self._lock(user.id):
            return await self._gate(handler, event, data, bot, chat, user)

    async def _gate(self, handler, event: Update, data: dict[str, Any], bot: Bot, chat, user) -> Any:
        deps = self.deps
        is_admin = await deps.is_admin(user.id)
        data["is_admin"] = is_admin
        u = await deps.db.touch_user(user.id, user.username, user.first_name, user.last_name)
        data["user"] = u
        data["lang"] = u.lang or (user.language_code if user.language_code in ("uz", "ru", "en") else "uz")

        # 3. blocked by an admin
        if u.blocked and not is_admin:
            if event.callback_query:
                await _answer(event.callback_query)
            return None

        if not is_admin:
            s = await deps.db.settings()
            # 4. rate limit. Button presses get three times the message allowance (a wizard is
            # many taps), and a limited press always gets a short "slow down" toast instead of
            # a silent spinner, so the bot never looks dead.
            per_min, burst = int(s.get("rate_per_min") or 60), int(s.get("burst_per_5s") or 15)
            cq = event.callback_query
            allowed = (
                await deps.store.hit(user.id, max(per_min * 3, 60), burst * 2, kind="c")
                if cq
                else await deps.store.hit(user.id, per_min, burst, kind="m")
            )
            if not allowed:
                if cq:
                    await _answer(cq, t(data["lang"], "slow_down"))
                elif await deps.store.first_warning(user.id):
                    await _say(bot, event, chat.id, t(data["lang"], "slow_down"))
                return None
            # 5. maintenance
            if s.get("maintenance"):
                await _say(bot, event, chat.id, t(data["lang"], "maintenance"))
                return None
            # 6. mandatory subscription, once a language is chosen (the language picker comes
            # first, so the subscribe screen is in the user's language; the language and check
            # buttons stay usable)
            exempt = cq and cq.data and (cq.data.startswith("lang:") or cq.data == "sub:check")
            if u.lang and not exempt:
                missing = await check_subscriptions(bot, deps, user.id)
                if missing:
                    await _subscribe_screen(bot, data, chat.id, missing)
                    if cq:
                        await _answer(cq)
                    return None
        return await handler(event, data)


async def _answer(cq: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    try:
        await cq.answer(text, show_alert=alert)
    except TelegramAPIError:
        pass


async def _say(bot: Bot, event: Update, chat_id: int, text: str) -> None:
    try:
        if event.callback_query:
            await event.callback_query.answer(text, show_alert=True)
        else:
            await bot.send_message(chat_id, text)
    except TelegramAPIError:
        pass


async def _subscribe_screen(bot: Bot, data: dict[str, Any], chat_id: int, missing: list[Any]) -> None:
    from .ui import show

    state: FSMContext = data["state"]
    await show(bot, state, chat_id, t(data["lang"], "subscribe"), subscribe_kb(data["lang"], missing))


def _describe(event: Update) -> str:
    """What the user did, for the log: button data and command names only, never free text
    (it may be a token, URL or secret)."""
    if event.callback_query:
        return f"button {event.callback_query.data!r}"
    msg = event.message
    if msg is None:
        return event.event_type
    text = msg.text or ""
    if text.startswith("/"):
        return f"command {text.split()[0][:32]!r}"
    if text:
        return f"text ({len(text)} chars)"
    return f"{msg.content_type} message"
