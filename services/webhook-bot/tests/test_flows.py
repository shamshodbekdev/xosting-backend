"""User flows end to end through the real dispatcher, middlewares and handlers."""

import pytest

from app.texts import t

from .conftest import BAD_TOKEN, OUR_TOKEN, USER_TOKEN, USER_TOKEN2, redis_dump

U = 5001


async def start(env, uid=U, lang="uz"):
    await env.send(uid, "/start")
    assert "lang:uz" in env.last_markup()
    await env.press(uid, f"lang:{lang}")
    assert "a:set" in env.last_markup()


async def give_token(env, uid=U, token=USER_TOKEN) -> int:
    env.session.reset()
    mid = await env.send(uid, token)
    deleted = [m.message_id for m in env.session.of("DeleteMessage")]
    assert mid in deleted, "token message must be deleted"
    return mid


async def test_first_start_language_then_menu(env):
    await env.send(U, "/start")
    assert t("uz", "choose_lang") in env.last_text()
    await env.press(U, "lang:ru")
    assert t("ru", "menu.set") in str(env.session.calls[-1][1].reply_markup)
    assert (await env.deps.db.get_user(U)).lang == "ru"
    # second /start: straight to the menu
    await env.send(U, "/start")
    assert "a:set" in env.last_markup() and "lang:uz" not in env.last_markup()
    urls = env.last_markup()
    assert "https://bot.xosting.net" in urls and "https://xosting.net" in urls


async def test_set_webhook_wizard_full(env):
    await start(env)
    await env.press(U, "a:set")
    assert t("uz", "ask_token").split("\n")[0] in env.last_text()
    await give_token(env)
    assert "test_a_bot" in env.last_text() and t("uz", "ask_url").split("\n")[0] in env.last_text()
    # bad URLs
    await env.send(U, "http://example.uz/hook")
    assert "https://" in env.last_text()
    await env.send(U, "https://example.uz:8080/hook")
    assert "8080" in env.last_text()
    await env.send(U, "https://example.uz/hook")
    assert "⚙️" in env.last_text()
    # options: drop, max 10, custom updates, generated secret
    await env.press(U, "o:drop")
    await env.press(U, "o:max")
    await env.press(U, "mx:10")
    await env.press(U, "o:upd")
    await env.press(U, "u:none")
    await env.press(U, "u:0")  # message
    await env.press(U, "u:13")  # callback_query
    await env.press(U, "u:22")  # chat_member (not in the default set)
    await env.press(U, "o:back")
    await env.press(U, "o:sec")
    await env.press(U, "s:gen")
    secret = (await env.fsm(U))["wiz"]["secret"]
    assert len(secret) == 48
    await env.press(U, "o:next")
    assert "example.uz/hook" in env.last_text() and "set:go" in env.last_markup()
    await env.press(U, "set:go")
    token, method, params = env.tg.calls[-1]
    assert (token, method) == (USER_TOKEN, "setWebhook")
    assert params == {"url": "https://example.uz/hook", "max_connections": 10,
                      "allowed_updates": ["message", "callback_query", "chat_member"],
                      "secret_token": secret, "drop_pending_updates": True}  # fmt: skip
    assert "✅" in env.last_text() and secret in env.last_text()
    ops = await env.deps.db.pool.fetch("SELECT op, ok FROM ops WHERE user_id = $1", U)
    assert [(r["op"], r["ok"]) for r in ops] == [("set", True)]


async def test_set_webhook_own_secret_and_default_updates(env):
    await start(env)
    await env.press(U, "a:set")
    await give_token(env)
    await env.send(U, "https://example.uz/h2")
    await env.press(U, "o:upd")
    await env.press(U, "u:def")
    await env.press(U, "o:back")
    await env.press(U, "o:sec")
    await env.press(U, "s:own")
    await env.send(U, "bad secret!")
    assert "secret_token" in env.last_text()
    await env.send(U, "My_Secret-1")
    await env.press(U, "o:next")
    await env.press(U, "set:go")
    assert env.tg.calls[-1][2] == {"url": "https://example.uz/h2", "allowed_updates": [], "secret_token": "My_Secret-1"}


async def test_set_webhook_api_error_explained(env):
    await start(env)
    await env.press(U, "a:set")
    await give_token(env)
    await env.send(U, "https://invalid.example/h")
    await env.press(U, "o:next")
    await env.press(U, "set:go")
    assert "Failed to resolve host" in env.last_text() and "💡" in env.last_text()
    op = await env.deps.db.pool.fetchrow("SELECT ok, error FROM ops WHERE user_id = $1", U)
    assert op["ok"] is False and "resolve" in op["error"]


async def test_delete_with_confirmation_and_drop(env):
    await start(env)
    await env.press(U, "a:set")
    await give_token(env)
    await env.send(U, "https://example.uz/h")
    await env.press(U, "o:next")
    await env.press(U, "set:go")
    # delete: the session bot is offered without retyping the token
    await env.press(U, "m:menu")
    await env.press(U, "a:del")
    assert "pk:s" in env.last_markup()
    await env.press(U, "pk:s")
    assert "example.uz/h" in env.last_text() and "d:go" in env.last_markup()
    n_before = len(env.tg.calls)
    await env.press(U, "d:drop")
    assert "✅" in str(env.session.calls[-1][1].reply_markup)
    assert not [c for c in env.tg.calls[n_before:] if c[1] == "deleteWebhook"], "no delete before confirming"
    await env.press(U, "d:go")
    assert env.tg.calls[-1][1:] == ("deleteWebhook", {"drop_pending_updates": True})
    assert env.tg.webhooks[USER_TOKEN]["url"] == ""


async def test_bot_info_and_webhook_info_with_refresh(env):
    await start(env)
    await env.press(U, "a:me")
    await give_token(env)
    text = env.last_text()
    assert "test_a_bot" in text and "<code>can_join_groups</code>" in text and "r:me" in env.last_markup()
    await env.press(U, "r:me")
    assert env.tg.calls[-1][1] == "getMe"
    env.tg.webhooks[USER_TOKEN] = {"url": "https://e.uz/h", "has_custom_certificate": False, "pending_update_count": 3,
                                   "last_error_date": 1764756000,
                                   "last_error_message": "Wrong response from the webhook: 404 Not Found"}  # fmt: skip
    await env.press(U, "m:menu")
    await env.press(U, "a:info")
    await env.press(U, "pk:s")
    text = env.last_text()
    assert "404 Not Found" in text and "🔴" in text and "2025-12-03 15:00:00" in text and "💡" in text
    await env.press(U, "r:info")
    assert env.tg.calls[-1][1] == "getWebhookInfo"


async def test_token_expiry_asks_again(env):
    await start(env)
    await env.press(U, "a:me")
    await give_token(env)
    await env.redis.delete(f"wb:tok:{U}")  # 10-minute TTL elapsed
    await env.press(U, "r:me")
    assert t("uz", "token_expired").split(".")[0] in env.last_text()
    assert await env.redis.ttl(f"wb:tok:{U}") == -2


async def test_session_token_ttl_and_never_plain_in_redis(env):
    await start(env)
    await env.press(U, "a:info")
    await give_token(env)
    ttl = await env.redis.ttl(f"wb:tok:{U}")
    assert 590 <= ttl <= 600
    dump = await redis_dump(env.redis)
    assert USER_TOKEN not in dump and USER_TOKEN.split(":")[1] not in dump


async def test_invalid_and_own_token(env):
    await start(env)
    await env.press(U, "a:me")
    await env.send(U, "not a token")
    assert t("uz", "token_bad").split(".")[0] in env.last_text()
    await give_token(env, token=BAD_TOKEN)
    assert "Unauthorized" in env.last_text() and "💡" in env.last_text()
    await give_token(env, token=OUR_TOKEN)
    assert t("uz", "token_self").split(".")[0] in env.last_text()
    assert await env.redis.get(f"wb:tok:{U}") is None


async def test_token_deleted_in_any_state_and_from_blocked_or_flooding_users(env):
    await start(env)
    mid = await give_token(env)  # idle state: deleted, and the bot is taken as the session bot
    assert "@test_a_bot" in env.last_text() and "a:set" in env.last_markup()
    await env.deps.db.set_blocked(U, True)
    env.session.reset()
    mid = await env.send(U, f"look {USER_TOKEN2}")
    assert [m.message_id for m in env.session.of("DeleteMessage")] == [mid]
    assert not env.session.of("SendMessage")  # blocked: silence otherwise


async def test_tokens_never_in_logs_or_errors(env, caplog):
    await start(env)
    await env.press(U, "a:me")
    env.tg.down = True
    await give_token(env)
    assert t("uz", "net_err").split(".")[0] in env.last_text()
    assert USER_TOKEN not in caplog.text
    rows = await env.deps.db.pool.fetch("SELECT message FROM errors")
    assert all(USER_TOKEN not in r["message"] for r in rows)


async def test_my_bots_encrypted_save_pick_delete(env):
    await start(env)
    await env.press(U, "m:bots")
    assert "b:on" in env.last_markup()
    await env.press(U, "b:on")
    await env.press(U, "a:me")
    await give_token(env)
    await env.press(U, "m:menu")
    await env.press(U, "a:me")
    await give_token(env, token=USER_TOKEN2)
    rows = await env.deps.db.pool.fetch(
        "SELECT id, bot_id, token_enc, token_hint FROM saved_bots WHERE user_id = $1", U
    )
    assert {r["bot_id"] for r in rows} == {123456789, 222222222}
    for r in rows:
        assert USER_TOKEN.encode() not in bytes(r["token_enc"]) and USER_TOKEN2.encode() not in bytes(r["token_enc"])
        assert env.deps.cipher.decrypt(r["token_enc"]) in (USER_TOKEN, USER_TOKEN2)
    # list never shows a full token
    env.session.reset()
    await env.press(U, "m:bots")
    assert USER_TOKEN not in env.session.outgoing_blob() and "••••5678" in env.last_text()
    # pick a saved bot after the session expired
    await env.redis.delete(f"wb:tok:{U}")
    await env.press(U, "m:menu")
    await env.press(U, "a:me")
    saved_a = next(r["id"] for r in rows if r["bot_id"] == 123456789)
    assert f"pk:{saved_a}" in env.last_markup()
    await env.press(U, f"pk:{saved_a}")
    assert env.tg.calls[-1][0] == USER_TOKEN and "test_a_bot" in env.last_text()
    # delete one, then turn saving off (deletes the rest)
    await env.press(U, "m:bots")
    await env.press(U, f"b:del:{saved_a}")
    assert len(await env.deps.db.list_bots(U)) == 1
    await env.press(U, "b:off")
    await env.press(U, "b:offy")
    assert await env.deps.db.list_bots(U) == []
    # another user cannot use or delete my rows
    await env.press(U, "b:on")
    await env.press(U, "a:me")
    await give_token(env)
    mine = (await env.deps.db.list_bots(U))[0]["id"]
    await start(env, uid=U + 1)
    n = len(env.tg.calls)
    await env.press(U + 1, f"b:del:{mine}")
    await env.press(U + 1, f"pk:{mine}")
    assert len(await env.deps.db.list_bots(U)) == 1
    assert not [c for c in env.tg.calls[n:] if c[0] == USER_TOKEN]
    assert await env.redis.get(f"wb:tok:{U + 1}") is None


async def test_groups_are_ignored_and_left(env):
    env.session.reset()
    await env.send(U, "/start", chat_type="group", chat_id=-100500)
    await env.send(U, USER_TOKEN, chat_type="supergroup", chat_id=-100501)
    assert env.session.calls == []
    assert await env.deps.db.get_user(U) is None


async def test_rate_limit_and_flood(env):
    await start(env)
    await env.deps.db.set_setting("rate_per_min", 10)
    await env.deps.db.set_setting("burst_per_5s", 8)
    env.session.reset()
    for _ in range(25):
        await env.send(U, "hello")
    slow = [m for m in env.session.of("SendMessage") if t("uz", "slow_down") in m.text]
    handled = [m for m in env.session.of("SendMessage") if t("uz", "use_buttons") in m.text]
    assert len(slow) == 1
    assert len(handled) <= 8  # burst limit (8 per 5 s) hits before the per-minute one


async def test_callback_burst_always_answered(env, monkeypatch):
    import app.store

    monkeypatch.setattr(app.store.time, "time", lambda: 1_800_000_002.0)  # one rate window for the whole test
    await start(env)
    await env.deps.db.set_setting("burst_per_5s", 8)  # buttons: twice that, 16 per 5 s
    env.session.reset()
    for _ in range(20):
        await env.press(U, "m:help")
    assert len(env.session.of("AnswerCallbackQuery")) == 20  # every press is answered (no spinner)
    assert (
        sum(1 for a in env.alerts() if a == t("uz", "slow_down")) == 5
    )  # 21 presses incl. the language one; each limited press says why
    assert not any(t("uz", "slow_down") in (m.text or "") for m in env.session.of("SendMessage"))


async def test_block_tracking(env):
    from datetime import datetime

    from aiogram.types import Chat, ChatMemberBanned, ChatMemberMember, ChatMemberUpdated, Update, User

    await start(env)
    u = User(id=U, is_bot=False, first_name="x")
    me = User(id=999999999, is_bot=True, first_name="b")
    upd = Update(update_id=777001, my_chat_member=ChatMemberUpdated(
        chat=Chat(id=U, type="private"), from_user=u, date=datetime.now(),
        old_chat_member=ChatMemberMember(user=me), new_chat_member=ChatMemberBanned(user=me, until_date=0)))  # fmt: skip
    await env.dp.feed_update(env.bot, upd)
    assert (await env.deps.db.get_user(U)).bot_blocked is True


async def test_fsm_never_holds_tokens(env):
    await start(env)
    await env.press(U, "m:bots")
    await env.press(U, "b:on")
    await env.press(U, "a:set")
    await give_token(env)
    await env.send(U, "https://example.uz/h")
    await env.press(U, "o:next")
    await env.press(U, "set:go")
    assert USER_TOKEN not in str(await env.fsm(U))
    dump = await redis_dump(env.redis)
    assert USER_TOKEN not in dump


async def test_stale_callback_answer_does_not_break_the_action(env):
    from aiogram.exceptions import TelegramBadRequest

    await start(env)
    env.session.hooks["AnswerCallbackQuery"] = lambda m: TelegramBadRequest(
        method=m, message="Bad Request: query is too old and response timeout expired or query ID is invalid"
    )
    await env.press(U, "a:me")
    assert t("uz", "ask_token").split("\n")[0] in env.last_text()
    assert not await env.deps.db.pool.fetchval("SELECT count(*) FROM errors")


async def test_botfather_message_accepted_as_token(env):
    await start(env)
    await env.press(U, "a:me")
    mid = await env.send(U, "Done! Congratulations on your new bot.\nUse this token to access the HTTP API:\n"
                         f"{USER_TOKEN}\nKeep your token secure")  # fmt: skip
    assert mid in [m.message_id for m in env.session.of("DeleteMessage")]
    assert "<code>123456789</code>" in env.last_text()  # getMe ran with the token from the text


async def test_cancel_command_leaves_the_wizard(env):
    await start(env)
    await env.press(U, "a:set")
    await env.send(U, "/cancel")
    assert "a:set" in env.last_markup()
    await env.send(U, "hello")  # no longer read as a token answer
    assert t("uz", "use_buttons") in env.last_text()


async def test_language_is_chosen_before_the_subscribe_screen(env):
    await env.deps.db.add_channel(-1001234567890, "Xosting News", "xosting_news", None, None)
    await env.deps.db.set_setting("channels_required", True)
    await env.send(U, "/start")
    assert "lang:ru" in env.last_markup()  # not the subscribe screen first
    await env.press(U, "lang:ru")
    assert env.last_text() == t("ru", "subscribe")


async def test_too_long_or_broken_html_falls_back_to_plain_text(env):
    from aiogram.exceptions import TelegramBadRequest

    await env.deps.db.set_setting("promo", "<b>promo</b> " + "x" * 5000)
    calls = []

    def edit(m):
        calls.append(m.parse_mode)
        if m.parse_mode is not None or len(m.text) > 4096:
            return TelegramBadRequest(method=m, message="Bad Request: can't parse entities")
        return None

    env.session.hooks["EditMessageText"] = edit
    await start(env)
    assert len(env.last_text()) <= 4096 and "<b>" not in env.last_text()


async def test_failed_connections_are_retried(env, monkeypatch):
    from aiogram.exceptions import TelegramNetworkError

    from app import session_mw

    monkeypatch.setattr(session_mw, "CONNECT_RETRIES", (0, 0, 0))
    await start(env)
    failures = {"n": 2}

    def flaky(m):
        if failures["n"]:
            failures["n"] -= 1
            return TelegramNetworkError(method=m, message="HTTP Client says - ClientConnectorError: Cannot connect "
                                        "to host api.telegram.org:443 ssl:default [Connection reset by peer]")  # fmt: skip
        return None

    env.session.hooks["SendMessage"] = flaky
    env.session.reset()
    await env.send(U, "/help")
    assert len(env.session.of("SendMessage")) == 3  # two resets, then delivered
    assert not await env.deps.db.pool.fetchval("SELECT count(*) FROM errors")


async def test_user_bot_calls_retry_failed_connections(monkeypatch):
    import aiohttp

    from app import tgapi

    monkeypatch.setattr(tgapi, "CONNECT_RETRIES", (0, 0, 0))
    client = tgapi.TelegramClient()
    calls = {"n": 0}

    async def post(token, method, data):
        calls["n"] += 1
        if calls["n"] < 3:
            raise aiohttp.ClientConnectorError(None, OSError(104, "Connection reset by peer"))
        return {"ok": True, "result": True}

    monkeypatch.setattr(client, "_post", post)
    assert (await client.call("t", "getMe"))["ok"] and calls["n"] == 3
    calls["n"] = -10
    with pytest.raises(tgapi.NetworkError):
        await client.call("t", "getMe")


def test_log_line_never_contains_free_text():
    from aiogram.types import Chat, Message, Update, User

    from app.middlewares import _describe

    msg = Message(message_id=1, date=0, chat=Chat(id=1, type="private"), from_user=User(id=1, is_bot=False,
                  first_name="x"), text=USER_TOKEN)  # fmt: skip
    assert USER_TOKEN not in _describe(Update(update_id=1, message=msg))
