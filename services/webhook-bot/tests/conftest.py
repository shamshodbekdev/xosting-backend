"""Test harness: a real PostgreSQL database (TEST_DATABASE_URL), fakeredis, a fake Telegram
session that records every request our bot makes, and a fake Bot API for users' bots."""

from __future__ import annotations

import itertools
import json
import os
from datetime import datetime

import asyncpg
import fakeredis
import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatFullInfo,
    ChatMemberAdministrator,
    ChatMemberLeft,
    ChatMemberMember,
    Message,
    MessageId,
    Update,
    User,
)

from app.config import Config
from app.crypto import TokenCipher
from app.db import DB
from app.main import build_dispatcher
from app.middlewares import Deps
from app.store import Store
from app.tgapi import NetworkError

OUR_TOKEN = "999999999:" + "Z" * 35
OUR_ID = 999999999
OWNER = 6586600123
ADMIN = 8993053917
USER_TOKEN = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345678"[:35]
USER_TOKEN2 = "222222222:" + "Q" * 34 + "x"
BAD_TOKEN = "123456789:" + "B" * 35  # right shape, Telegram says Unauthorized

DSN = os.environ.get("TEST_DATABASE_URL")
_ids = itertools.count(1)


def pytest_collection_modifyitems(config, items):
    if not DSN:
        skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
        for it in items:
            if "env" in getattr(it, "fixturenames", ()):
                it.add_marker(skip)


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[tuple[str, object]] = []
        self.hooks: dict[str, object] = {}
        self.members: dict[tuple[int, int], str] = {}  # (chat, user) -> status
        self._mid = itertools.count(1000)

    def reset(self):
        self.calls.clear()

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    def of(self, name: str) -> list:
        return [m for n, m in self.calls if n == name]

    def outgoing_blob(self) -> str:
        """Everything our bot sent to Telegram, as one string (for 'no token leaked' checks)."""
        return "\n".join(repr(m) for _, m in self.calls)

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram interface
        name = type(method).__name__
        self.calls.append((name, method))
        hook = self.hooks.get(name)
        if hook:
            r = hook(method)
            if isinstance(r, Exception):
                raise r
            if r is not None:
                return r
        now = datetime.now()
        if name in ("SendMessage", "SendDocument"):
            return Message(message_id=next(self._mid), date=now, chat=Chat(id=method.chat_id, type="private"),
                           text=getattr(method, "text", None))  # fmt: skip
        if name == "EditMessageText":
            return Message(message_id=method.message_id, date=now, chat=Chat(id=method.chat_id, type="private"),
                           text=method.text)  # fmt: skip
        if name == "CopyMessage":
            return MessageId(message_id=next(self._mid))
        if name in ("DeleteMessage", "AnswerCallbackQuery", "SetMyCommands", "DeleteMyCommands", "LeaveChat",
                    "SetWebhook"):  # fmt: skip
            return True
        if name == "GetChatMember":
            status = self.members.get((method.chat_id, method.user_id), "left")
            u = User(id=method.user_id, is_bot=False, first_name="x")
            if status == "administrator":
                return ChatMemberAdministrator.model_construct(user=u, status="administrator")
            return ChatMemberMember(user=u) if status == "member" else ChatMemberLeft(user=u)
        if name == "GetChat":
            return ChatFullInfo(id=-1001234567890, type="channel", title="Xosting News", username="xosting_news",
                                accent_color_id=0, max_reaction_count=11, accepted_gift_types={
                                    "unlimited_gifts": False, "limited_gifts": False, "unique_gifts": False,
                                    "premium_subscription": False, "gifts_from_channels": False})  # fmt: skip
        if name == "GetMe":
            return User(id=OUR_ID, is_bot=True, first_name="Xosting", username="xosting_webhook_bot")
        raise NotImplementedError(name)

    async def close(self):
        pass

    async def stream_content(self, *a, **k):  # pragma: no cover
        yield b""


class FakeTG:
    """Bot API of users' bots."""

    def __init__(self):
        self.bots = {
            USER_TOKEN: {
                "id": 123456789,
                "is_bot": True,
                "first_name": "Test Bot",
                "username": "test_a_bot",
                "can_join_groups": True,
                "can_read_all_group_messages": False,
                "supports_inline_queries": False,
            },  # fmt: skip
            USER_TOKEN2: {"id": 222222222, "is_bot": True, "first_name": "Second", "username": "test_b_bot"},
            OUR_TOKEN: {"id": OUR_ID, "is_bot": True, "first_name": "Xosting", "username": "xosting_webhook_bot"},
        }
        self.webhooks: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.down = False

    async def call(self, token, method, params=None):
        params = params or {}
        self.calls.append((token, method, params))
        if self.down:
            raise NetworkError("network")
        if token not in self.bots:
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}
        wh = self.webhooks.setdefault(token, {"url": "", "has_custom_certificate": False, "pending_update_count": 0})
        if method == "getMe":
            return {"ok": True, "result": self.bots[token]}
        if method == "getWebhookInfo":
            return {"ok": True, "result": dict(wh)}
        if method == "setWebhook":
            if "invalid" in params["url"]:
                return {"ok": False, "error_code": 400,
                        "description": "Bad Request: bad webhook: Failed to resolve host: Name or service not known"}  # fmt: skip
            wh.clear()
            wh.update({"url": params["url"], "has_custom_certificate": False, "pending_update_count": 0,
                       "max_connections": int(params.get("max_connections", 40))})  # fmt: skip
            if "allowed_updates" in params:
                au = params["allowed_updates"]
                if au:
                    wh["allowed_updates"] = au
            return {"ok": True, "result": True, "description": "Webhook was set"}
        if method == "deleteWebhook":
            wh.update({"url": "", "pending_update_count": 0})
            return {"ok": True, "result": True, "description": "Webhook was deleted"}
        return {"ok": False, "error_code": 404, "description": "Not Found"}


class Env:
    def __init__(self, dp, bot, session, tg, deps, redis):
        self.dp, self.bot, self.session, self.tg, self.deps, self.redis = dp, bot, session, tg, deps, redis
        self._mid = itertools.count(1)

    @staticmethod
    def user(uid: int) -> User:
        return User(id=uid, is_bot=False, first_name=f"U{uid}", username=f"user{uid}", language_code="uz")

    async def send(self, uid: int, text: str, chat_type: str = "private", chat_id: int | None = None) -> int:
        mid = next(self._mid)
        upd = Update(update_id=next(_ids), message=Message(
            message_id=mid, date=datetime.now(), chat=Chat(id=chat_id or uid, type=chat_type),
            from_user=self.user(uid), text=text))  # fmt: skip
        await self.dp.feed_update(self.bot, upd)
        return mid

    async def press(self, uid: int, data: str, mid: int | None = None) -> None:
        if mid is None:
            mid = (await self.fsm(uid)).get("panel") or 1
        upd = Update(update_id=next(_ids), callback_query=CallbackQuery(
            id=str(next(_ids)), from_user=self.user(uid), chat_instance="ci", data=data,
            message=Message(message_id=mid, date=datetime.now(), chat=Chat(id=uid, type="private"), text="panel")))  # fmt: skip
        await self.dp.feed_update(self.bot, upd)

    async def fsm(self, uid: int) -> dict:
        from aiogram.fsm.storage.base import StorageKey

        return await self.dp.storage.get_data(StorageKey(bot_id=OUR_ID, chat_id=uid, user_id=uid))

    def last_text(self) -> str:
        for name, m in reversed(self.session.calls):
            if name in ("SendMessage", "EditMessageText"):
                return m.text
        return ""

    def last_markup(self) -> list[str]:
        for name, m in reversed(self.session.calls):
            if name in ("SendMessage", "EditMessageText"):
                rm = m.reply_markup
                return [b.callback_data or b.url for row in (rm.inline_keyboard if rm else []) for b in row]
        return []

    def alerts(self) -> list[str]:
        return [m.text for m in self.session.of("AnswerCallbackQuery") if m.text]


@pytest.fixture
async def env():
    pool = await asyncpg.create_pool(DSN.replace("postgresql+asyncpg://", "postgresql://"), min_size=1, max_size=4)
    async with pool.acquire() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    db = DB(pool)
    await db.migrate()
    cfg = Config(token=OUR_TOKEN, owner_id=OWNER, seed_admin_ids=[ADMIN], database_url=DSN, redis_url="redis://fake",
                 enc_keys=[TokenCipher.new_key()], webhook_url="https://bot.xosting.net/tg/webhook",
                 webhook_secret="s" * 32)  # fmt: skip
    await db.seed_admins(cfg.seed_admin_ids)
    # tests click fast: lift the limits (the rate-limit tests set their own)
    await db.set_setting("rate_per_min", 10000)
    await db.set_setting("burst_per_5s", 10000)
    redis = fakeredis.FakeAsyncRedis()
    cipher = TokenCipher(cfg.enc_keys)
    tg = FakeTG()
    deps = Deps(cfg=cfg, db=db, store=Store(redis, cipher), tg=tg, cipher=cipher, bot_id=OUR_ID)
    storage = RedisStorage(redis, key_builder=DefaultKeyBuilder(prefix="wb:fsm"))
    from app.handlers import admin as admin_h
    from app.handlers import user as user_h
    from app.handlers import wizard as wizard_h

    for r in (admin_h.router, user_h.router, wizard_h.router, user_h.fallback):
        r._parent_router = None  # module routers attach to one dispatcher; tests build one each
    dp = build_dispatcher(deps, storage)
    session = FakeSession()
    bot = Bot(OUR_TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    from app.session_mw import RetryFailedConnections, TolerantCallbackAnswers

    session.middleware(TolerantCallbackAnswers())
    session.middleware(RetryFailedConnections())
    e = Env(dp, bot, session, tg, deps, redis)
    yield e
    await redis.aclose()
    await pool.close()


async def redis_dump(redis) -> str:
    """Every key and value in Redis, decoded loosely (for leak checks)."""
    out = []
    async for k in redis.scan_iter("*"):
        t = await redis.type(k)
        if t == b"string":
            v = await redis.get(k)
        elif t == b"hash":
            v = json.dumps({a.decode(): b.decode(errors="replace") for a, b in (await redis.hgetall(k)).items()})
        else:
            v = b""
        out.append(f"{k!r}={v!r}")
    return "\n".join(out)
