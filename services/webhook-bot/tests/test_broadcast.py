"""Broadcast: preview, confirm, rate-limit handling, blocked users, cancel, report."""

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

import app.broadcast as bc_mod

from .conftest import ADMIN
from .test_flows import start

USERS = [8001, 8002, 8003, 8004, 8005]


async def setup_users(env):
    for u in USERS:
        await start(env, uid=u)
    await start(env, uid=ADMIN)


async def test_broadcast_full_flow(env, monkeypatch):
    monkeypatch.setattr(bc_mod, "RATE_DELAY", 0)
    await setup_users(env)
    retried = set()

    def copy_hook(m):
        if m.chat_id == 8002:
            return TelegramForbiddenError(method=m, message="Forbidden: bot was blocked by the user")
        if m.chat_id == 8003 and 8003 not in retried:
            retried.add(8003)
            return TelegramRetryAfter(method=m, message="Too Many Requests: retry after 0", retry_after=0)
        if m.chat_id == 8004:
            return TelegramBadRequest(method=m, message="Bad Request: message is too long")
        return None

    env.session.hooks["CopyMessage"] = copy_hook
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:bc")
    src = await env.send(ADMIN, "Yangilik: <b>bot</b>!")
    await env.send(ADMIN, "Sayt | https://xosting.net")
    preview = env.session.of("CopyMessage")[-1]
    assert preview.chat_id == ADMIN and preview.message_id == src
    assert preview.reply_markup.inline_keyboard[0][0].url == "https://xosting.net"
    assert "ad:bcgo" in env.last_markup()
    env.session.reset()
    await env.press(ADMIN, "ad:bcgo")
    import asyncio

    from app.handlers import admin as admin_mod

    await asyncio.gather(*admin_mod._tasks)
    sent_to = [m.chat_id for m in env.session.of("CopyMessage")]
    assert set(sent_to) == {*USERS, ADMIN} and sent_to.count(8003) == 2  # retried after flood wait
    row = await env.deps.db.pool.fetchrow("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 1")
    assert row["status"] == "done" and row["total"] == 6
    assert (row["delivered"], row["blocked"], row["failed"]) == (4, 1, 1)
    assert (await env.deps.db.get_user(8002)).bot_blocked
    final = env.session.of("EditMessageText")[-1].text
    assert "yakunlandi" in final and "Yetkazildi: <b>4</b>" in final and "Bloklagan: <b>1</b>" in final
    assert await env.deps.store.bc_running() is None


async def test_broadcast_cancel(env, monkeypatch):
    monkeypatch.setattr(bc_mod, "RATE_DELAY", 0)
    await setup_users(env)
    sent = []

    def copy_hook(m):
        sent.append(m.chat_id)
        if len(sent) == 2:
            # admin presses cancel while it runs
            import asyncio

            asyncio.get_event_loop().create_task(env.deps.store.bc_cancel(1))
        return None

    env.session.hooks["CopyMessage"] = copy_hook
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:bc")
    await env.send(ADMIN, "Test")
    await env.press(ADMIN, "ad:bcskip")
    sent.clear()
    await env.press(ADMIN, "ad:bcgo")
    import asyncio

    from app.handlers import admin as admin_mod

    await asyncio.gather(*admin_mod._tasks)
    row = await env.deps.db.pool.fetchrow("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 1")
    assert row["status"] == "cancelled" and row["delivered"] < 6
    assert "bekor qilindi" in env.session.of("EditMessageText")[-1].text


async def test_broadcast_refuses_tokens_and_non_media(env):
    await setup_users(env)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:bc")
    await env.send(ADMIN, "token 123456789:AbCdEfGhIjKlMnOpQrStUvWxYz012345678")
    assert "tokeniga oʻxshash" in env.last_text()


async def test_non_admin_cannot_start_or_cancel(env):
    await setup_users(env)
    env.session.reset()
    await env.press(8001, "ad:bcgo")
    await env.press(8001, "ad:bcx:1")
    assert env.session.names() == ["AnswerCallbackQuery", "AnswerCallbackQuery"]
    assert not await env.deps.store.bc_cancelled(1)
