"""One 'panel' message per user, edited in place; keyboards."""

from __future__ import annotations

import asyncio
import html
import logging
import re

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup, Message

from .render import NOT_DEFAULT, UPDATE_TYPES
from .texts import LANG_NAMES, LANGS, t

log = logging.getLogger(__name__)


def kb(*rows: list[B]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


def cb(text: str, data: str) -> B:
    return B(text=text, callback_data=data)


MAX_TEXT = 4096


def plain(text: str, limit: int = MAX_TEXT) -> str:
    """HTML removed and entities decoded, cut to Telegram's limit: the last-resort form."""
    out = html.unescape(re.sub(r"<[^>]+>", "", text))
    return out if len(out) <= limit else out[: limit - 1] + "…"


def _bad_text(e: TelegramBadRequest) -> bool:
    m = str(e).lower()
    return "too long" in m or "can't parse entities" in m or "unsupported start tag" in m


async def show(
    bot: Bot, state: FSMContext, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None,
    message: Message | None = None, new: bool = False,
) -> int | None:  # fmt: skip
    """Edits the user's panel message (or `message`, from a button press) in place; sends a
    new one only when that is impossible. Text Telegram refuses (too long, broken HTML from a
    custom welcome/promo) is sent as plain text instead of failing. Returns the panel's id."""
    data = await state.get_data()
    mid = message.message_id if message else data.get("panel")
    variants = [(text, "HTML")] if len(text) <= MAX_TEXT else []
    variants.append((plain(text), None))
    if mid and not new:
        for body, mode in variants:
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=mid, text=body, reply_markup=markup,
                                            parse_mode=mode)  # fmt: skip
                await state.update_data(panel=mid)
                return mid
            except TelegramBadRequest as e:
                if "message is not modified" in str(e):
                    await state.update_data(panel=mid)
                    return mid
                if _bad_text(e):
                    continue  # try the plain form
                break  # too old, deleted, or a media message: a new panel
            except TelegramRetryAfter as e:
                log.warning("edit flood wait %ss", e.retry_after)
                await asyncio.sleep(min(e.retry_after, 5))
                break
    for body, mode in variants:
        try:
            sent = await bot.send_message(chat_id, body, reply_markup=markup, parse_mode=mode)
        except TelegramForbiddenError:
            return None
        except TelegramBadRequest as e:
            if _bad_text(e) and mode is not None:
                continue
            raise
        await state.update_data(panel=sent.message_id)
        return sent.message_id
    return None


async def safe_delete(bot: Bot, chat_id: int, message_id: int) -> bool:
    try:
        return await bot.delete_message(chat_id, message_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False


# ---------------------------------------------------------------------- keyboards
def lang_kb() -> InlineKeyboardMarkup:
    return kb([cb(LANG_NAMES[x], f"lang:{x}") for x in LANGS])


def menu_kb(lang: str, site: str, hosting: str) -> InlineKeyboardMarkup:
    return kb(
        [cb(t(lang, "menu.set"), "a:set"), cb(t(lang, "menu.del"), "a:del")],
        [cb(t(lang, "menu.me"), "a:me"), cb(t(lang, "menu.info"), "a:info")],
        [cb(t(lang, "menu.bots"), "m:bots"), cb(t(lang, "menu.help"), "m:help")],
        [cb(t(lang, "menu.lang"), "m:lang")],
        [B(text=t(lang, "menu.site"), url=site), B(text=t(lang, "menu.hosting"), url=hosting)],
    )


def back_menu(lang: str) -> list[B]:
    return [cb(t(lang, "btn.menu"), "m:menu")]


def result_kb(lang: str, refresh: str | None = None, extra: list[B] | None = None) -> InlineKeyboardMarkup:
    return kb([cb(t(lang, "btn.refresh"), refresh)] if refresh else [], extra or [], back_menu(lang))


def mark(v: bool) -> str:
    return "✅" if v else "⬜️"


def options_kb(lang: str, o: dict) -> InlineKeyboardMarkup:
    return kb(
        [cb(t(lang, "opt.drop", mark=mark(o.get("drop", False))), "o:drop")],
        [cb(t(lang, "opt.updates"), "o:upd"), cb(t(lang, "opt.max"), "o:max")],
        [cb(t(lang, "opt.secret"), "o:sec")],
        [cb(t(lang, "opt.next"), "o:next")],
        [cb(t(lang, "btn.cancel"), "m:menu")],
    )


MAX_PRESETS = [0, 1, 5, 10, 20, 40, 60, 80, 100]  # 0 = not sent (Telegram default 40)


def max_kb(lang: str, cur: int | None) -> InlineKeyboardMarkup:
    def b(n: int) -> B:
        label = t(lang, "max.keep") if n == 0 else str(n)
        return cb(("• " if (cur or 0) == n else "") + label, f"mx:{n}")

    return kb(
        [b(0)], [b(n) for n in MAX_PRESETS[1:5]], [b(n) for n in MAX_PRESETS[5:]], [cb(t(lang, "btn.back"), "o:back")]
    )


def updates_kb(lang: str, mode: str, chosen: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [
            cb(("• " if mode == "keep" else "") + t(lang, "upd.btn_keep"), "u:keep"),
            cb(("• " if mode == "default" else "") + t(lang, "upd.btn_default"), "u:def"),
        ]
    ]
    items = []
    for i, name in enumerate(UPDATE_TYPES):
        on = mode == "custom" and name in chosen
        items.append(cb(f"{mark(on)} {name}{' *' if name in NOT_DEFAULT else ''}", f"u:{i}"))
    rows += [items[i : i + 2] for i in range(0, len(items), 2)]
    rows.append([cb(t(lang, "upd.all"), "u:all"), cb(t(lang, "upd.none"), "u:none")])
    rows.append([cb(t(lang, "btn.back"), "o:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def secret_kb(lang: str) -> InlineKeyboardMarkup:
    return kb(
        [cb(t(lang, "secret.gen"), "s:gen"), cb(t(lang, "secret.own"), "s:own")],
        [cb(t(lang, "secret.clear"), "s:clr")],
        [cb(t(lang, "btn.back"), "o:back")],
    )
