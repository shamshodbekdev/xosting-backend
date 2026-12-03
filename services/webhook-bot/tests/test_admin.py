"""Admin panel: access control, features, and that admins can never see tokens."""

from aiogram.types import BufferedInputFile

from app.texts import t

from .conftest import ADMIN, OWNER, USER_TOKEN
from .test_flows import give_token, start

U = 7001
ADMIN_SCREENS = ["ad:stats", "ad:users", "ad:bc", "ad:ch", "ad:set", "ad:err", "ad:csv", "ad:adm", "ad:home"]


async def test_non_admin_gets_no_reply_to_panel(env):
    await start(env, uid=U)
    env.session.reset()
    await env.send(U, "/panel")
    assert env.session.calls == []  # not a single request: no reply, no "unknown command"


async def test_non_admin_admin_buttons_do_nothing(env):
    await start(env, uid=U)
    for data in [*ADMIN_SCREENS, "ad:ub:1", "ad:uu:1", "ad:mt", "ad:rl:120", "ad:chtg", "ad:admadd", "ad:bcgo",
                 "ad:errc", "ad:admrm:8993053917"]:  # fmt: skip
        env.session.reset()
        await env.press(U, data)
        assert env.session.names() == ["AnswerCallbackQuery"], data
        assert env.session.calls[0][1].text is None
    s = await env.deps.db.settings()
    assert s["maintenance"] is False and s["rate_per_min"] == 10000
    assert ADMIN in await env.deps.db.admin_ids()


async def test_admin_panel_screens(env):
    await start(env, uid=ADMIN)
    env.session.reset()
    await env.send(ADMIN, "/panel")
    assert "Admin panel" in env.last_text() and "ad:adm" not in env.last_markup()  # admin, not owner
    await env.press(ADMIN, "ad:stats")
    assert "Statistika" in env.last_text()
    await env.press(ADMIN, "ad:adm")
    assert env.alerts()[-1] == "Faqat bot egasi uchun"
    await start(env, uid=OWNER)
    await env.send(OWNER, "/panel")
    assert "ad:adm" in env.last_markup()


async def test_stats_counts_ops(env):
    await start(env, uid=U)
    await env.press(U, "a:me")
    await give_token(env, uid=U)
    await start(env, uid=ADMIN)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:stats")
    text = env.last_text()
    assert "Jami foydalanuvchilar: <b>2</b>" in text and "getMe: 1 / 1 / 1" in text and "100.0%" in text


async def test_user_search_block_unblock(env):
    await start(env, uid=U)
    await start(env, uid=ADMIN)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:users")
    await env.send(ADMIN, f"@user{U}")
    assert f"<code>{U}</code>" in env.last_text()
    await env.press(ADMIN, f"ad:ub:{U}")
    assert (await env.deps.db.get_user(U)).blocked
    env.session.reset()
    await env.send(U, "/start")
    assert not env.session.of("SendMessage")  # blocked users get silence
    await env.press(ADMIN, "ad:users")
    await env.send(ADMIN, str(U))
    await env.press(ADMIN, f"ad:uu:{U}")
    assert not (await env.deps.db.get_user(U)).blocked
    # admins cannot be blocked
    await env.press(ADMIN, f"ad:ub:{OWNER}")
    assert not (await env.deps.db.get_user(OWNER) or type("u", (), {"blocked": False})).blocked


async def test_admins_never_see_tokens(env):
    await start(env, uid=U)
    await env.press(U, "m:bots")
    await env.press(U, "b:on")
    await env.press(U, "a:me")
    await give_token(env, uid=U)
    await env.deps.db.log_error("test", f"failure for https://api.telegram.org/bot{USER_TOKEN}/getMe", U)
    enc = bytes((await env.deps.db.pool.fetchrow("SELECT token_enc FROM saved_bots"))["token_enc"])
    await start(env, uid=OWNER)
    env.session.reset()
    await env.send(OWNER, "/panel")
    for data in ADMIN_SCREENS:
        await env.press(OWNER, data)
    await env.press(OWNER, "ad:users")
    await env.send(OWNER, str(U))
    blob = env.session.outgoing_blob()
    docs = [m.document for m in env.session.of("SendDocument")]
    assert docs and isinstance(docs[0], BufferedInputFile)
    csv_text = docs[0].data.decode("utf-8-sig")
    for haystack in (blob, csv_text):
        assert USER_TOKEN not in haystack
        assert USER_TOKEN.split(":")[1] not in haystack
        assert enc.decode() not in haystack
    assert "&lt;token-redacted&gt;" in blob  # the error log shows the redacted text (HTML-escaped)
    assert f"{U}," in csv_text and "saved_bots" in csv_text.splitlines()[0]


async def test_owner_manages_admins(env):
    await start(env, uid=OWNER)
    await env.send(OWNER, "/panel")
    await env.press(OWNER, "ad:adm")
    await env.press(OWNER, "ad:admadd")
    await env.send(OWNER, "4242")
    assert 4242 in await env.deps.db.admin_ids()
    await env.press(OWNER, "ad:admrm:4242")
    assert 4242 not in await env.deps.db.admin_ids()
    # an admin cannot add admins even with a crafted state
    await start(env, uid=ADMIN)
    await env.press(ADMIN, "ad:admadd")
    assert 4242 not in await env.deps.db.admin_ids()


async def test_maintenance_mode(env):
    await start(env, uid=U)
    await start(env, uid=ADMIN)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:set")
    await env.press(ADMIN, "ad:mt")
    assert (await env.deps.db.settings())["maintenance"] is True
    env.session.reset()
    await env.send(U, "/start")
    assert env.last_text() == t("uz", "maintenance")
    env.session.reset()
    await env.send(ADMIN, "/start")
    assert "a:set" in env.last_markup()  # admins still work


async def test_settings_rate_welcome_promo(env):
    await start(env, uid=ADMIN)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:set")
    await env.press(ADMIN, "ad:rl:120")
    await env.press(ADMIN, "ad:rb:25")
    s = await env.deps.db.settings()
    assert s["rate_per_min"] == 120 and s["burst_per_5s"] == 25
    await env.press(ADMIN, "ad:wl")
    await env.send(ADMIN, "uz: Salom!\nru: Привет!")
    assert (await env.deps.db.settings())["welcome"] == {"uz": "Salom!", "ru": "Привет!"}
    await env.press(ADMIN, "ad:pr")
    await env.send(ADMIN, "Hosting: xosting.net")
    await start(env, uid=U, lang="ru")
    assert env.last_text().startswith("Привет!") and "Hosting: xosting.net" in env.last_text()
    await env.press(ADMIN, "ad:wlr")
    await env.press(ADMIN, "ad:prr")
    s = await env.deps.db.settings()
    assert s["welcome"] is None and s["promo"] is None


async def test_mandatory_channels(env):
    await start(env, uid=U)
    await start(env, uid=ADMIN)
    await env.send(ADMIN, "/panel")
    await env.press(ADMIN, "ad:ch")
    await env.press(ADMIN, "ad:chtg")
    assert env.alerts()[-1] == "Avval kanal qoʻshing"
    await env.press(ADMIN, "ad:chadd")
    await env.send(ADMIN, "@xosting_news")
    assert "admin emas" in env.last_text()
    env.session.members[(-1001234567890, 999999999)] = "administrator"
    await env.send(ADMIN, "@xosting_news")
    assert len(await env.deps.db.channels()) == 1
    await env.press(ADMIN, "ad:chtg")
    assert (await env.deps.db.settings())["channels_required"] is True
    env.session.reset()
    await env.send(U, "/start")
    assert env.last_text() == t("uz", "subscribe") and "https://t.me/xosting_news" in env.last_markup()
    await env.press(U, "sub:check")
    assert env.alerts()[-1] == t("uz", "subscribe.still")
    env.session.members[(-1001234567890, U)] = "member"
    await env.press(U, "sub:check")
    assert "a:set" in env.last_markup()
    # admins are never gated
    env.session.reset()
    await env.send(ADMIN, "/start")
    assert "a:set" in env.last_markup()


async def test_csv_has_no_formula_injection(env):
    from app.handlers.admin import _cell

    assert _cell("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _cell("@x") == "'@x" and _cell("ok") == "ok"
