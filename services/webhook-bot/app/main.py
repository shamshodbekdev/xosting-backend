"""@xosting_webhook_bot: aiohttp webhook server (aiogram 3).

POST /tg/webhook   Telegram updates; X-Telegram-Bot-Api-Secret-Token must match
GET  /healthz      200 if PostgreSQL, Redis and our own webhook are healthy, else 503
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, ErrorEvent
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from redis.asyncio import Redis

from .config import Config
from .crypto import TokenCipher
from .db import DB
from .handlers import admin, user, wizard
from .middlewares import Deps, Gate
from .redact import redact, setup_logging
from .session_mw import RetryFailedConnections, TolerantCallbackAnswers
from .store import Store
from .texts import t
from .tgapi import TelegramClient

log = logging.getLogger("webhook_bot")
ALLOWED_UPDATES = ["message", "callback_query", "my_chat_member"]

COMMANDS = {
    "uz": [("start", "Bosh menyu"), ("help", "Yordam"), ("lang", "Tilni oʻzgartirish")],
    "ru": [("start", "Главное меню"), ("help", "Помощь"), ("lang", "Сменить язык")],
    "en": [("start", "Main menu"), ("help", "Help"), ("lang", "Change language")],
}


def build_dispatcher(deps: Deps, storage) -> Dispatcher:
    dp = Dispatcher(storage=storage, deps=deps)
    dp.update.outer_middleware(Gate(deps))
    # order matters: admin first (state-filtered + /panel), then user, the wizard, fallbacks last
    dp.include_routers(admin.router, user.router, wizard.router, user.fallback)

    @dp.errors()
    async def on_error(event: ErrorEvent, bot: Bot) -> bool:
        upd = event.update
        uid = None
        chat_id = None
        if upd.message:
            uid, chat_id = upd.message.from_user.id if upd.message.from_user else None, upd.message.chat.id
        elif upd.callback_query:
            uid = upd.callback_query.from_user.id
            chat_id = upd.callback_query.message.chat.id if upd.callback_query.message else None
        log.error("update %s failed: %s", upd.update_id, redact(repr(event.exception)), exc_info=event.exception)
        with contextlib.suppress(Exception):
            await deps.db.log_error(type(event.exception).__name__, repr(event.exception), uid)
        if chat_id:
            with contextlib.suppress(Exception):
                u = await deps.db.get_user(uid) if uid else None
                lang = u.lang if u else "uz"
                if upd.callback_query:
                    await upd.callback_query.answer(t(lang, "error"), show_alert=True)
                else:
                    await bot.send_message(chat_id, t(lang, "error"))
        return True

    return dp


async def set_commands_for(bot: Bot, chat_id: int, admin: bool) -> None:
    cmds = [BotCommand(command=c, description=d) for c, d in COMMANDS["uz"]]
    if admin:
        cmds.append(BotCommand(command="panel", description="Admin panel"))
    with contextlib.suppress(TelegramAPIError):
        if admin:
            await bot.set_my_commands(cmds, scope=BotCommandScopeChat(chat_id=chat_id))
        else:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=chat_id))


async def set_commands(bot: Bot, deps: Deps) -> None:
    for lang, items in COMMANDS.items():
        cmds = [BotCommand(command=c, description=d) for c, d in items]
        with contextlib.suppress(TelegramAPIError):
            await bot.set_my_commands(
                cmds, scope=BotCommandScopeDefault(), language_code=None if lang == "uz" else lang
            )
    for uid in {deps.cfg.owner_id, *await deps.db.admin_ids()}:
        await set_commands_for(bot, uid, admin=True)


class WebhookHealth:
    """Our own webhook, checked every minute (cached for /healthz)."""

    def __init__(self, bot: Bot, cfg: Config):
        self.bot, self.cfg = bot, cfg
        self.ok, self.detail, self.checked = True, "not checked yet", 0.0

    async def check(self) -> None:
        try:
            info = await self.bot.get_webhook_info()
        except TelegramAPIError as e:
            self.ok, self.detail = False, f"getWebhookInfo failed: {type(e).__name__}"
            return
        now = time.time()
        recent_err = info.last_error_date and now - info.last_error_date.timestamp() < 600
        if info.url != self.cfg.webhook_url:
            self.ok, self.detail = False, "webhook url differs"
        elif recent_err and (info.pending_update_count or 0) > 0:
            self.ok, self.detail = False, f"delivery error: {info.last_error_message}"
        elif (info.pending_update_count or 0) > 100:
            self.ok, self.detail = False, f"{info.pending_update_count} pending updates"
        else:
            self.ok, self.detail = True, f"ok, pending {info.pending_update_count}"
        self.checked = now

    async def loop(self) -> None:
        while True:
            with contextlib.suppress(Exception):
                await self.check()
            await asyncio.sleep(60)


async def create_app(cfg: Config | None = None) -> web.Application:
    cfg = cfg or Config.from_env()
    setup_logging(cfg.log_level)
    cipher = TokenCipher(cfg.enc_keys)
    db = await DB.connect(cfg.database_url)
    await db.seed_admins(cfg.seed_admin_ids)
    await db.bc_mark_interrupted()
    redis = Redis.from_url(cfg.redis_url)
    store = Store(redis, cipher)
    await store.bc_unlock()
    bot = Bot(cfg.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    bot.session.middleware(TolerantCallbackAnswers())
    bot.session.middleware(RetryFailedConnections())
    me = await bot.get_me()
    deps = Deps(cfg=cfg, db=db, store=store, tg=TelegramClient(), cipher=cipher, bot_id=me.id)
    # FSM in Redis; data expires after a day of inactivity. Never holds tokens.
    storage = RedisStorage(redis, key_builder=DefaultKeyBuilder(prefix="wb:fsm"), state_ttl=86400, data_ttl=86400)
    dp = build_dispatcher(deps, storage)
    health = WebhookHealth(bot, cfg)

    app = web.Application(client_max_size=1024 * 1024)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=cfg.webhook_secret).register(app, path=cfg.webhook_path)
    setup_application(app, dp, bot=bot)

    async def healthz(_: web.Request) -> web.Response:
        checks = {}
        try:
            checks["postgres"] = await asyncio.wait_for(db.ping(), 5)
        except Exception:  # noqa: BLE001
            checks["postgres"] = False
        try:
            checks["redis"] = bool(await asyncio.wait_for(redis.ping(), 5))
        except Exception:  # noqa: BLE001
            checks["redis"] = False
        checks["webhook"] = health.ok
        ok = all(checks.values())
        return web.json_response(
            {"ok": ok, **checks, "webhook_detail": redact(health.detail)}, status=200 if ok else 503
        )

    app.router.add_get("/healthz", healthz)

    async def on_startup(_: web.Application) -> None:
        if cfg.set_webhook_on_start:
            await bot.set_webhook(cfg.webhook_url, secret_token=cfg.webhook_secret, allowed_updates=ALLOWED_UPDATES,
                                  max_connections=40, drop_pending_updates=False)  # fmt: skip
            log.info("webhook set to %s", cfg.webhook_url)
        await set_commands(bot, deps)
        app["health_task"] = asyncio.create_task(health.loop())

    async def on_cleanup(_: web.Application) -> None:
        app["health_task"].cancel()
        await deps.tg.close()
        await db.close()
        await redis.aclose()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    log.info("@%s ready", me.username)
    return app


def main() -> None:
    cfg = Config.from_env()
    web.run_app(create_app(cfg), host=cfg.listen_host, port=cfg.listen_port, access_log=None, print=None)


if __name__ == "__main__":
    main()
