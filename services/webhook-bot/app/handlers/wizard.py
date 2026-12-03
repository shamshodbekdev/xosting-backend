"""Set / delete webhook wizards, bot info and webhook info.

Token flow: a session bot (token in Redis, encrypted, 10 minutes), a saved bot (My bots),
or a new token typed by the user (that message was already deleted by the gate).
"""

from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..crypto import mask
from ..db import User
from ..middlewares import Deps
from ..redact import find_token
from ..render import (
    UPDATE_TYPES,
    explain,
    gen_secret,
    render_api_error,
    render_me,
    render_webhook_info,
    valid_secret,
    validate_url,
)
from ..texts import t
from ..tgapi import NetworkError
from ..ui import cb, kb, max_kb, options_kb, result_kb, safe_delete, secret_kb, show, updates_kb

log = logging.getLogger(__name__)
router = Router(name="wizard")

ACTIONS = ("set", "del", "me", "info")


class W(StatesGroup):
    token = State()
    url = State()
    secret = State()


def bot_line(lang: str, meta: dict | None) -> str:
    if not meta:
        return ""
    return t(lang, "bot_line", name=escape(meta.get("name") or ""), username=escape(meta.get("username") or "?"))


def cancel_kb(lang: str):
    return kb([cb(t(lang, "btn.cancel"), "m:menu")])


# ---------------------------------------------------------------------- choosing the bot
@router.callback_query(F.data.startswith("a:"))
async def begin(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str, user: User) -> None:
    action = cq.data[2:]
    if action not in ACTIONS:
        await cq.answer()
        return
    await cq.answer()
    await state.update_data(action=action, wiz=None)
    await ask_bot(bot, state, cq.message.chat.id, deps, lang, cq.from_user.id, cq.message)


async def ask_bot(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, lang: str, uid: int, message=None,
                  prefix: str = "") -> None:  # fmt: skip
    data = await state.get_data()
    rows = []
    meta = data.get("bot")
    if meta and await deps.store.get_token(uid):
        rows.append([cb(f"🕒 @{meta.get('username') or meta.get('id')}", "pk:s")])
    for b in await deps.db.list_bots(uid):
        rows.append([cb(f"💾 @{b['bot_username'] or b['bot_id']}", f"pk:{b['id']}")])
    await state.set_state(W.token)
    if rows:
        rows.append([cb(t(lang, "btn.new_token"), "pk:new")])
        rows.append([cb(t(lang, "btn.cancel"), "m:menu")])
        await show(bot, state, chat_id, prefix + t(lang, "ask_token_or_pick"), kb(*rows), message)
    else:
        await show(bot, state, chat_id, prefix + t(lang, "ask_token"), cancel_kb(lang), message)


@router.callback_query(F.data.startswith("pk:"))
async def pick(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    uid, chat_id, what = cq.from_user.id, cq.message.chat.id, cq.data[3:]
    if what == "new":
        await state.set_state(W.token)
        await show(bot, state, chat_id, t(lang, "ask_token"), cancel_kb(lang), cq.message)
        return
    if what == "s":
        if not await deps.store.get_token(uid):
            await ask_bot(bot, state, chat_id, deps, lang, uid, cq.message, t(lang, "token_expired") + "\n\n")
            return
        await proceed(bot, state, chat_id, deps, lang, uid, cq.message)
        return
    try:
        row = await deps.db.bot_token_enc(uid, int(what))
    except ValueError:
        row = None
    token = deps.cipher.decrypt(row["token_enc"]) if row else None
    if not token:
        await ask_bot(bot, state, chat_id, deps, lang, uid, cq.message)
        return
    await deps.store.put_token(uid, token)
    await state.update_data(bot={"id": row["bot_id"], "username": row["bot_username"], "name": row["bot_name"]})
    await proceed(bot, state, chat_id, deps, lang, uid, cq.message)


@router.message(W.token)
async def got_token(message: Message, state: FSMContext, bot: Bot, deps: Deps, lang: str, user: User) -> None:
    # The gate already deleted the message if it held anything token-shaped.
    chat_id, uid = message.chat.id, message.from_user.id
    token = find_token(message.text) or find_token(message.caption)
    if not token:
        await safe_delete(bot, chat_id, message.message_id)
        await show(bot, state, chat_id, t(lang, "token_bad"), cancel_kb(lang))
        return
    try:
        resp = await deps.tg.call(token, "getMe")
    except NetworkError:
        await show(bot, state, chat_id, t(lang, "net_err"), cancel_kb(lang))
        return
    if not resp.get("ok"):
        desc = str(resp.get("description") or "")
        await show(bot, state, chat_id,
                   t(lang, "token_invalid", desc=escape(desc), explain=explain(lang, desc, "api")), cancel_kb(lang))  # fmt: skip
        return
    me = resp["result"]
    if me.get("id") == deps.bot_id:
        await show(bot, state, chat_id, t(lang, "token_self"), cancel_kb(lang))
        return
    await deps.store.put_token(uid, token)
    meta = {"id": me.get("id"), "username": me.get("username"), "name": me.get("first_name")}
    await state.update_data(bot=meta)
    if user.save_tokens:
        await deps.db.save_bot(uid, me["id"], me.get("username"), me.get("first_name"),
                               deps.cipher.encrypt(token), mask(token))  # fmt: skip
    data = await state.get_data()
    if data.get("action") in ACTIONS:
        note = t(lang, "token_deleted_note") + "\n\n"
    else:
        note = t(lang, "token_ok_pick", username=escape(me.get("username") or str(me.get("id"))))
    await proceed(bot, state, chat_id, deps, lang, uid, None, note, me_cached=resp)


@router.message(StateFilter(None), F.func(lambda m: find_token(m.text) or find_token(m.caption)))
async def idle_token(message: Message, state: FSMContext, bot: Bot, deps: Deps, lang: str, user: User) -> None:
    """A token sent from the menu: the gate already deleted the message; take the bot as the
    session bot and let the user choose what to do with it."""
    await state.update_data(action=None, wiz=None)
    await got_token(message, state, bot, deps, lang, user)


# ---------------------------------------------------------------------- dispatch to the action
async def session_token(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, lang: str, uid: int, message=None):
    token = await deps.store.get_token(uid)
    if not token:
        await ask_bot(bot, state, chat_id, deps, lang, uid, message, t(lang, "token_expired") + "\n\n")
    return token


async def proceed(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, lang: str, uid: int, message=None,
                  note: str = "", me_cached: dict | None = None) -> None:  # fmt: skip
    data = await state.get_data()
    action = data.get("action")
    if action not in ACTIONS:
        from .user import send_menu

        await state.set_state(None)
        await send_menu(bot, state, chat_id, deps, lang, message, note=note.strip() or None)
        return
    if action == "me":
        await state.set_state(None)
        await do_me(bot, state, chat_id, deps, lang, uid, message, note, me_cached)
    elif action == "info":
        await state.set_state(None)
        await do_info(bot, state, chat_id, deps, lang, uid, message, note)
    elif action == "set":
        await state.set_state(W.url)
        line = bot_line(lang, data.get("bot"))
        await show(
            bot, state, chat_id, note + (line + "\n\n" if line else "") + t(lang, "ask_url"), cancel_kb(lang), message
        )
    elif action == "del":
        await state.set_state(None)
        await state.update_data(del_drop=False)
        await del_screen(bot, state, chat_id, deps, lang, uid, message, note)


async def _call(bot, state, chat_id, deps: Deps, lang, uid, method, params=None, message=None, op=None):
    """Calls the Bot API for the session bot. Returns the response, or None after showing
    the error screen (token expired or network)."""
    token = await session_token(bot, state, chat_id, deps, lang, uid, message)
    if not token:
        return None
    try:
        resp = await deps.tg.call(token, method, params)
    except NetworkError:
        if op:
            await deps.db.log_op(uid, op, False, "network")
        await show(bot, state, chat_id, t(lang, "net_err"), result_kb(lang), message)
        return None
    if op:
        meta = (await state.get_data()).get("bot") or {}
        await deps.db.log_op(uid, op, bool(resp.get("ok")), None if resp.get("ok") else resp.get("description"),
                             meta.get("id"))  # fmt: skip
    return resp


async def with_promo(deps: Deps, text: str) -> str:
    promo = (await deps.db.settings()).get("promo")
    return text + ("\n\n" + str(promo) if promo else "")


async def do_me(bot, state, chat_id, deps: Deps, lang, uid, message=None, note="", cached=None):
    resp = cached
    if resp is None:
        resp = await _call(bot, state, chat_id, deps, lang, uid, "getMe", message=message, op="me")
        if resp is None:
            return
    else:
        await deps.db.log_op(uid, "me", True, None, resp["result"].get("id"))
    text = render_me(lang, resp["result"]) if resp.get("ok") else render_api_error(lang, resp)
    await show(bot, state, chat_id, note + await with_promo(deps, text), result_kb(lang, "r:me"), message)


async def do_info(bot, state, chat_id, deps: Deps, lang, uid, message=None, note=""):
    resp = await _call(bot, state, chat_id, deps, lang, uid, "getWebhookInfo", message=message, op="info")
    if resp is None:
        return
    data = await state.get_data()
    line = bot_line(lang, data.get("bot"))
    text = render_webhook_info(lang, resp["result"]) if resp.get("ok") else render_api_error(lang, resp)
    text = note + (line + "\n\n" if line else "") + text
    await show(bot, state, chat_id, await with_promo(deps, text), result_kb(lang, "r:info"), message)


@router.callback_query(F.data.in_({"r:me", "r:info"}))
async def refresh(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    action = "me" if cq.data == "r:me" else "info"
    await state.update_data(action=action)
    fn = do_me if action == "me" else do_info
    await fn(bot, state, cq.message.chat.id, deps, lang, cq.from_user.id, cq.message)


@router.callback_query(F.data == "x:info")
async def to_info(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    await state.update_data(action="info")
    await do_info(bot, state, cq.message.chat.id, deps, lang, cq.from_user.id, cq.message)


# ---------------------------------------------------------------------- set webhook
def wiz_defaults(url: str) -> dict:
    return {"url": url, "max": 0, "mode": "keep", "upd": [], "secret": None, "drop": False}


def describe(lang: str, w: dict) -> dict:
    mode = w["mode"]
    upd = t(lang, "upd.keep") if mode == "keep" else t(lang, "upd.default") if mode == "default" else (
        t(lang, "upd.custom", n=len(w["upd"])) + ": " + escape(", ".join(w["upd"]))
    )  # fmt: skip
    return {
        "url": escape(w["url"]),
        "max": w["max"] or t(lang, "max.keep"),
        "updates": upd,
        "secret": f"<code>{escape(w['secret'])}</code>" if w["secret"] else t(lang, "secret.none"),
        "drop": t(lang, "yes" if w["drop"] else "no"),
    }


async def options_screen(bot, state, chat_id, lang, message=None) -> None:
    w = (await state.get_data()).get("wiz")
    await show(bot, state, chat_id, t(lang, "opts", **describe(lang, w)), options_kb(lang, w), message)


@router.message(W.url)
async def got_url(message: Message, state: FSMContext, bot: Bot, lang: str) -> None:
    chat_id = message.chat.id
    url = (message.text or "").strip()
    await safe_delete(bot, chat_id, message.message_id)  # keep the chat to one panel
    err = validate_url(lang, url)
    if err:
        await show(bot, state, chat_id, t(lang, "url_bad", err=escape(err)), cancel_kb(lang))
        return
    await state.set_state(None)
    await state.update_data(wiz=wiz_defaults(url))
    await options_screen(bot, state, chat_id, lang)


async def _wiz(cq: CallbackQuery, state: FSMContext, lang: str) -> dict | None:
    w = (await state.get_data()).get("wiz")
    if not w:
        await cq.answer(t(lang, "expired_screen"))
    return w


@router.callback_query(F.data.startswith("o:"))
async def option(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    w = await _wiz(cq, state, lang)
    if not w:
        return
    await cq.answer()
    chat_id, what = cq.message.chat.id, cq.data[2:]
    if what == "drop":
        w["drop"] = not w["drop"]
        await state.update_data(wiz=w)
        await options_screen(bot, state, chat_id, lang, cq.message)
    elif what == "back":
        await state.set_state(None)
        await options_screen(bot, state, chat_id, lang, cq.message)
    elif what == "max":
        await show(bot, state, chat_id, t(lang, "pick_max"), max_kb(lang, w["max"]), cq.message)
    elif what == "upd":
        await show(bot, state, chat_id, t(lang, "pick_updates"), updates_kb(lang, w["mode"], w["upd"]), cq.message)
    elif what == "sec":
        cur = f"<code>{escape(w['secret'])}</code>" if w["secret"] else t(lang, "secret.none")
        await show(bot, state, chat_id, t(lang, "pick_secret", secret=cur), secret_kb(lang), cq.message)
    elif what == "next":
        meta = (await state.get_data()).get("bot")
        text = t(lang, "confirm_set", bot=bot_line(lang, meta), **describe(lang, w))
        await show(bot, state, chat_id, text,
                   kb([cb(t(lang, "btn.confirm"), "set:go")], [cb(t(lang, "btn.back"), "o:back")],
                      [cb(t(lang, "btn.cancel"), "m:menu")]), cq.message)  # fmt: skip


@router.callback_query(F.data.startswith("mx:"))
async def pick_max(cq: CallbackQuery, state: FSMContext, bot: Bot, lang: str) -> None:
    w = await _wiz(cq, state, lang)
    if not w:
        return
    await cq.answer()
    try:
        n = int(cq.data[3:])
    except ValueError:
        n = 0
    w["max"] = n if 1 <= n <= 100 else 0
    await state.update_data(wiz=w)
    await options_screen(bot, state, cq.message.chat.id, lang, cq.message)


@router.callback_query(F.data.startswith("u:"))
async def pick_updates(cq: CallbackQuery, state: FSMContext, bot: Bot, lang: str) -> None:
    w = await _wiz(cq, state, lang)
    if not w:
        return
    await cq.answer()
    what = cq.data[2:]
    if what == "keep":
        w["mode"], w["upd"] = "keep", []
    elif what == "def":
        w["mode"], w["upd"] = "default", []
    elif what == "all":
        w["mode"], w["upd"] = "custom", list(UPDATE_TYPES)
    elif what == "none":
        w["mode"], w["upd"] = "custom", []
    elif what.isdigit() and int(what) < len(UPDATE_TYPES):
        name = UPDATE_TYPES[int(what)]
        chosen = list(w["upd"]) if w["mode"] == "custom" else []
        chosen = [x for x in chosen if x != name] if name in chosen else chosen + [name]
        w["mode"], w["upd"] = "custom", [x for x in UPDATE_TYPES if x in chosen]
    # an empty custom list would mean "default" to Telegram: say so explicitly instead
    if w["mode"] == "custom" and not w["upd"] and what != "none":
        w["mode"] = "default"
    await state.update_data(wiz=w)
    await show(
        bot, state, cq.message.chat.id, t(lang, "pick_updates"), updates_kb(lang, w["mode"], w["upd"]), cq.message
    )


@router.callback_query(F.data.startswith("s:"))
async def pick_secret(cq: CallbackQuery, state: FSMContext, bot: Bot, lang: str) -> None:
    w = await _wiz(cq, state, lang)
    if not w:
        return
    await cq.answer()
    what, chat_id = cq.data[2:], cq.message.chat.id
    if what == "own":
        await state.set_state(W.secret)
        await show(bot, state, chat_id, t(lang, "ask_secret"), kb([cb(t(lang, "btn.back"), "o:back")]), cq.message)
        return
    w["secret"] = gen_secret() if what == "gen" else None
    await state.update_data(wiz=w)
    await options_screen(bot, state, chat_id, lang, cq.message)


@router.message(W.secret)
async def got_secret(message: Message, state: FSMContext, bot: Bot, lang: str) -> None:
    chat_id = message.chat.id
    value = (message.text or "").strip()
    await safe_delete(bot, chat_id, message.message_id)
    w = (await state.get_data()).get("wiz")
    if not w:
        await state.set_state(None)
        return
    if not valid_secret(value):
        await show(bot, state, chat_id, t(lang, "v.secret") + "\n\n" + t(lang, "ask_secret"),
                   kb([cb(t(lang, "btn.back"), "o:back")]))  # fmt: skip
        return
    w["secret"] = value
    await state.set_state(None)
    await state.update_data(wiz=w)
    await options_screen(bot, state, chat_id, lang)


@router.callback_query(F.data == "set:go")
async def set_go(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    w = await _wiz(cq, state, lang)
    if not w:
        return
    await cq.answer()
    chat_id, uid = cq.message.chat.id, cq.from_user.id
    params: dict = {"url": w["url"]}
    if w["max"]:
        params["max_connections"] = w["max"]
    if w["mode"] == "default":
        params["allowed_updates"] = []
    elif w["mode"] == "custom":
        params["allowed_updates"] = w["upd"]
    if w["secret"]:
        params["secret_token"] = w["secret"]
    if w["drop"]:
        params["drop_pending_updates"] = True
    resp = await _call(bot, state, chat_id, deps, lang, uid, "setWebhook", params, cq.message, op="set")
    if resp is None:
        return
    meta = (await state.get_data()).get("bot")
    if resp.get("ok"):
        text = t(lang, "set_ok", bot=bot_line(lang, meta), url=escape(w["url"]))
        if w["secret"]:
            text += t(lang, "set_secret_note", secret=escape(w["secret"]))
        await state.update_data(wiz=None, action="info")
        markup = result_kb(lang, None, [cb(t(lang, "btn.info"), "x:info")])
    else:
        text = render_api_error(lang, resp)
        markup = kb([cb(t(lang, "btn.back"), "o:back")], [cb(t(lang, "btn.menu"), "m:menu")])
    await show(bot, state, chat_id, await with_promo(deps, text), markup, cq.message)


# ---------------------------------------------------------------------- delete webhook
async def del_screen(bot, state, chat_id, deps: Deps, lang, uid, message=None, note=""):
    resp = await _call(bot, state, chat_id, deps, lang, uid, "getWebhookInfo", message=message)
    if resp is None:
        return
    if not resp.get("ok"):
        await show(bot, state, chat_id, render_api_error(lang, resp), result_kb(lang), message)
        return
    data = await state.get_data()
    drop = bool(data.get("del_drop"))
    url = resp["result"].get("url") or "—"
    text = note + t(
        lang, "confirm_del", bot=bot_line(lang, data.get("bot")), url=escape(url), drop=t(lang, "yes" if drop else "no")
    )
    markup = kb(
        [cb(t(lang, "del_drop", mark="✅" if drop else "⬜️"), "d:drop")],
        [cb(t(lang, "btn.confirm"), "d:go")],
        [cb(t(lang, "btn.cancel"), "m:menu")],
    )
    await show(bot, state, chat_id, text, markup, message)


@router.callback_query(F.data == "d:drop")
async def del_toggle(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    data = await state.get_data()
    await state.update_data(del_drop=not data.get("del_drop"))
    await del_screen(bot, state, cq.message.chat.id, deps, lang, cq.from_user.id, cq.message)


@router.callback_query(F.data == "d:go")
async def del_go(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    chat_id, uid = cq.message.chat.id, cq.from_user.id
    data = await state.get_data()
    params = {"drop_pending_updates": True} if data.get("del_drop") else {}
    resp = await _call(bot, state, chat_id, deps, lang, uid, "deleteWebhook", params, cq.message, op="del")
    if resp is None:
        return
    if resp.get("ok"):
        text = t(lang, "del_ok", bot=bot_line(lang, data.get("bot")))
        await state.update_data(action="info", del_drop=False)
        markup = result_kb(lang, None, [cb(t(lang, "btn.info"), "x:info")])
    else:
        text = render_api_error(lang, resp)
        markup = result_kb(lang)
    await show(bot, state, chat_id, await with_promo(deps, text), markup, cq.message)
