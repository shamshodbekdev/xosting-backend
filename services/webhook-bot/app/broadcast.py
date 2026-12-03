"""Broadcast: copies the admin's message (text/photo/video, with URL buttons) to every user.

* ~25 messages/second (Telegram allows about 30/s to different chats), RetryAfter honoured
* Forbidden (user blocked the bot / deactivated) -> counted as blocked, user marked
* any other error -> counted as failed (logged without tokens)
* progress message edited every few seconds, with a cancel button; one broadcast at a time
"""

from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .ui import cb, kb

log = logging.getLogger(__name__)
RATE_DELAY = 0.04  # 25/s
PROGRESS_EVERY = 3.0


def parse_buttons(text: str) -> tuple[list[list[dict]], str | None]:
    """'Text | https://url' per line, ' ;; ' between buttons of one row."""
    rows: list[list[dict]] = []
    for n, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        row = []
        for part in line.split(";;"):
            label, sep, url = part.partition("|")
            label, url = label.strip(), url.strip()
            u = urlsplit(url)
            if not sep or not label or u.scheme not in ("https", "http", "tg") or not (u.netloc or u.scheme == "tg"):
                return [], f"{n}-qator notoʻgʻri: «{part.strip()[:60]}». Kutilgan: Matn | https://link"
            if len(label) > 64:
                return [], f"{n}-qator: tugma matni juda uzun (64 belgigacha)"
            row.append({"text": label, "url": url})
        if len(row) > 8:
            return [], f"{n}-qator: bir qatorda 8 tadan koʻp tugma"
        rows.append(row)
    if not rows:
        return [], "Tugmalar topilmadi"
    if len(rows) > 10:
        return [], "10 qatordan koʻp tugma"
    return rows, None


def buttons_markup(rows: list[list[dict]]) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=b["text"], url=b["url"]) for b in row] for row in rows]
    )


async def send_one(bot: Bot, uid: int, from_chat: int, mid: int, markup) -> str:
    """'ok' | 'blocked' | 'failed'"""
    for _ in range(3):
        try:
            await bot.copy_message(uid, from_chat, mid, reply_markup=markup)
            return "ok"
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 0.5)
        except TelegramForbiddenError:
            return "blocked"
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if "chat not found" in msg or "user is deactivated" in msg or "bot was blocked" in msg:
                return "blocked"
            return "failed"
        except TelegramAPIError:
            return "failed"
    return "failed"


async def run_broadcast(bot: Bot, deps, bid: int, bc: dict, targets: list[int], admin_chat: int, progress_id: int):
    delivered = failed = blocked = 0
    status = "done"
    markup = buttons_markup(bc.get("buttons") or [])
    last = 0.0
    started = time.monotonic()

    async def progress(final: bool = False):
        done = delivered + failed + blocked
        text = (
            f"📣 <b>#{bid}</b> {'yakunlandi' if final and status == 'done' else 'bekor qilindi' if final else 'yuborilmoqda'}\n\n"
            f"{done} / {len(targets)}\n✅ Yetkazildi: <b>{delivered}</b>\n⛔️ Bloklagan: <b>{blocked}</b>\n⚠️ Xato: <b>{failed}</b>"
            + (f"\n⏱ {time.monotonic() - started:.0f} s" if final else "")
        )
        markup_p = None if final else kb([cb("⏹ Bekor qilish", f"ad:bcx:{bid}")])
        try:
            await bot.edit_message_text(text, chat_id=admin_chat, message_id=progress_id, reply_markup=markup_p)
        except TelegramAPIError:
            pass

    try:
        for uid in targets:
            if await deps.store.bc_cancelled(bid):
                status = "cancelled"
                break
            result = await send_one(bot, uid, bc["chat"], bc["mid"], markup)
            if result == "ok":
                delivered += 1
            elif result == "blocked":
                blocked += 1
                await deps.db.set_bot_blocked(uid, True)
            else:
                failed += 1
            if time.monotonic() - last > PROGRESS_EVERY:
                last = time.monotonic()
                await progress()
                await deps.db.bc_update(bid, delivered, failed, blocked)
            await asyncio.sleep(RATE_DELAY)
    except Exception as e:  # noqa: BLE001 - report, never die silently
        status = "error"
        log.exception("broadcast %s crashed", bid)
        await deps.db.log_error("broadcast", f"#{bid}: {e!r}")
    finally:
        await deps.db.bc_update(bid, delivered, failed, blocked, status)
        await deps.store.bc_unlock()
        await progress(final=True)
    return {"delivered": delivered, "failed": failed, "blocked": blocked, "status": status}
