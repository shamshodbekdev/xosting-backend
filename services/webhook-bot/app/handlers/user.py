"""Start, language, menu, help, My bots, subscription re-check, block tracking, fallback."""

from __future__ import annotations

from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from ..db import User
from ..middlewares import Deps, check_subscriptions, subscribe_kb
from ..texts import LANGS, t
from ..ui import cb, kb, lang_kb, menu_kb, show

router = Router(name="user")


async def menu_text(deps: Deps, lang: str) -> str:
    s = await deps.db.settings()
    w = s.get("welcome")
    text = (w.get(lang) or w.get("uz")) if isinstance(w, dict) else w
    text = text or t(lang, "welcome")
    if s.get("promo"):
        text += "\n\n" + str(s["promo"])
    return text


async def send_menu(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, lang: str, message: Message | None = None,
                    new: bool = False, note: str | None = None) -> None:  # fmt: skip
    text = await menu_text(deps, lang)
    if note:
        text = note + "\n\n" + text
    await show(bot, state, chat_id, text, menu_kb(lang, deps.cfg.site_url, deps.cfg.hosting_url), message, new)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, bot: Bot, deps: Deps, user: User, lang: str) -> None:
    await state.set_state(None)
    await state.update_data(action=None, wiz=None)
    if not user.lang:
        await show(bot, state, message.chat.id, t(lang, "choose_lang"), lang_kb(), new=True)
        return
    await send_menu(bot, state, message.chat.id, deps, lang, new=True)


@router.message(Command("cancel"))
async def cancel_cmd(message: Message, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await state.set_state(None)
    await state.update_data(action=None, wiz=None)
    await send_menu(bot, state, message.chat.id, deps, lang, new=True)


@router.message(Command("lang"))
async def lang_cmd(message: Message, state: FSMContext, bot: Bot) -> None:
    await show(bot, state, message.chat.id, t("uz", "choose_lang"), lang_kb(), new=True)


@router.message(Command("help"))
async def help_cmd(message: Message, state: FSMContext, bot: Bot, lang: str) -> None:
    await show(bot, state, message.chat.id, t(lang, "help"), kb([cb(t(lang, "btn.menu"), "m:menu")]), new=True)


@router.callback_query(F.data.startswith("lang:"))
async def set_lang(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    lang = cq.data.split(":", 1)[1]
    if lang not in LANGS:
        await cq.answer()
        return
    await deps.db.set_lang(cq.from_user.id, lang)
    await cq.answer(t(lang, "lang_set"))
    # the subscription gate was skipped for the language button: apply it now
    missing = await check_subscriptions(bot, deps, cq.from_user.id) if not await deps.is_admin(cq.from_user.id) else []
    if missing:
        await show(bot, state, cq.message.chat.id, t(lang, "subscribe"), subscribe_kb(lang, missing), cq.message)
        return
    await send_menu(bot, state, cq.message.chat.id, deps, lang, cq.message)


@router.callback_query(F.data == "sub:check")
async def sub_check(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    missing = await check_subscriptions(bot, deps, cq.from_user.id)
    if missing:
        await cq.answer(t(lang, "subscribe.still"), show_alert=True)
        return
    await cq.answer()
    u = await deps.db.get_user(cq.from_user.id)
    if not (u and u.lang):
        await show(bot, state, cq.message.chat.id, t(lang, "choose_lang"), lang_kb(), cq.message)
        return
    await send_menu(bot, state, cq.message.chat.id, deps, lang, cq.message)


@router.callback_query(F.data == "m:menu")
async def to_menu(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await state.set_state(None)
    await state.update_data(action=None, wiz=None)
    await cq.answer()
    await send_menu(bot, state, cq.message.chat.id, deps, lang, cq.message)


@router.callback_query(F.data == "m:lang")
async def to_lang(cq: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cq.answer()
    await show(bot, state, cq.message.chat.id, t("uz", "choose_lang"), lang_kb(), cq.message)


@router.callback_query(F.data == "m:help")
async def to_help(cq: CallbackQuery, state: FSMContext, bot: Bot, lang: str) -> None:
    await cq.answer()
    await show(bot, state, cq.message.chat.id, t(lang, "help"), kb([cb(t(lang, "btn.menu"), "m:menu")]), cq.message)


# ---------------------------------------------------------------------- My bots
async def bots_screen(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, uid: int, lang: str, message=None):
    u = await deps.db.get_user(uid)
    bots = await deps.db.list_bots(uid)
    text = t(lang, "bots", state=t(lang, "on" if u.save_tokens else "off"))
    rows = []
    if u.save_tokens:
        text += t(lang, "bots.list") if bots else t(lang, "bots.empty")
        for b in bots:
            name = f"@{b['bot_username']}" if b["bot_username"] else str(b["bot_id"])
            text += f"\n• {escape(name)} — <code>{escape(b['token_hint'])}</code>"
            rows.append([cb(t(lang, "bots.del_btn", name=name), f"b:del:{b['id']}")])
        rows.append([cb(t(lang, "bots.disable"), "b:off")])
    else:
        rows.append([cb(t(lang, "bots.enable"), "b:on")])
    rows.append([cb(t(lang, "btn.menu"), "m:menu")])
    await show(bot, state, chat_id, text, kb(*rows), message)


@router.callback_query(F.data == "m:bots")
async def to_bots(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    await bots_screen(bot, state, cq.message.chat.id, deps, cq.from_user.id, lang, cq.message)


@router.callback_query(F.data == "b:on")
async def bots_on(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await deps.db.set_save_tokens(cq.from_user.id, True)
    await cq.answer()
    await bots_screen(bot, state, cq.message.chat.id, deps, cq.from_user.id, lang, cq.message)


@router.callback_query(F.data == "b:off")
async def bots_off_ask(cq: CallbackQuery, state: FSMContext, bot: Bot, lang: str) -> None:
    await cq.answer()
    await show(
        bot, state, cq.message.chat.id, t(lang, "bots.disable_confirm"),
        kb([cb(t(lang, "btn.confirm"), "b:offy")], [cb(t(lang, "btn.back"), "m:bots")]), cq.message,
    )  # fmt: skip


@router.callback_query(F.data == "b:offy")
async def bots_off(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await deps.db.set_save_tokens(cq.from_user.id, False)
    await cq.answer(t(lang, "bots.deleted"))
    await bots_screen(bot, state, cq.message.chat.id, deps, cq.from_user.id, lang, cq.message)


@router.callback_query(F.data.startswith("b:del:"))
async def bots_delete(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    try:
        sid = int(cq.data.rsplit(":", 1)[1])
    except ValueError:
        await cq.answer()
        return
    await deps.db.delete_bot(cq.from_user.id, sid)  # scoped to the caller's own rows
    await cq.answer(t(lang, "bots.deleted"))
    await bots_screen(bot, state, cq.message.chat.id, deps, cq.from_user.id, lang, cq.message)


# ---------------------------------------------------------------------- block tracking
@router.my_chat_member()
async def my_chat_member(event: ChatMemberUpdated, deps: Deps) -> None:
    if event.chat.type != "private":
        return
    status = event.new_chat_member.status
    if status == "kicked":
        await deps.db.set_bot_blocked(event.chat.id, True)
    elif status == "member":
        await deps.db.set_bot_blocked(event.chat.id, False)


# ---------------------------------------------------------------------- fallbacks (last router)
fallback = Router(name="fallback")


@fallback.message(Command("panel"))
async def panel_not_admin(message: Message) -> None:
    """Non-admins get no reply at all."""
    return


@fallback.message()
async def anything(message: Message, state: FSMContext, bot: Bot, deps: Deps, lang: str, user: User,
                   token_message_deleted: bool = False) -> None:  # fmt: skip
    if not user.lang:
        await show(bot, state, message.chat.id, t(lang, "choose_lang"), lang_kb(), new=True)
        return
    note = t(lang, "token_deleted_note") if token_message_deleted else t(lang, "use_buttons")
    await send_menu(bot, state, message.chat.id, deps, lang, new=True, note=note)


@fallback.callback_query()
async def stale_button(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps, lang: str) -> None:
    await cq.answer()
    await send_menu(bot, state, cq.message.chat.id, deps, lang, cq.message, note=t(lang, "expired_screen"))
