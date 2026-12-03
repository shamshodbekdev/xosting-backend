"""/panel — admins only (others get no reply). Admin texts are in Uzbek.

Admins can never see user tokens: no screen or export reads saved_bots.token_enc.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
from datetime import datetime
from html import escape
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from ..broadcast import buttons_markup, parse_buttons, run_broadcast
from ..middlewares import Deps
from ..redact import contains_token
from ..render import TASHKENT
from ..ui import cb, kb, safe_delete, show

log = logging.getLogger(__name__)
router = Router(name="admin")
_tasks: set[asyncio.Task] = set()


class AdminOnly(BaseMiddleware):
    """Drops every admin-router event from non-admins without a word."""

    async def __call__(self, handler, event, data: dict[str, Any]):
        if not data.get("is_admin"):
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except TelegramAPIError:
                    pass
            return None
        return await handler(event, data)


router.message.middleware(AdminOnly())
router.callback_query.middleware(AdminOnly())


class A(StatesGroup):
    user_search = State()
    bc_content = State()
    bc_buttons = State()
    channel_add = State()
    welcome = State()
    promo = State()
    admin_add = State()


def back(to: str = "ad:home") -> list:
    return [cb("⬅️ Orqaga", to)]


def home_kb(owner: bool):
    rows = [
        [cb("📊 Statistika", "ad:stats"), cb("👥 Foydalanuvchilar", "ad:users")],
        [cb("📣 Xabar yuborish", "ad:bc"), cb("📢 Majburiy obuna", "ad:ch")],
        [cb("⚙️ Sozlamalar", "ad:set"), cb("🧾 Xatolar", "ad:err")],
        [cb("📄 CSV eksport", "ad:csv")],
    ]
    if owner:
        rows.append([cb("👮 Adminlar", "ad:adm")])
    rows.append([cb("✖️ Yopish", "ad:close")])
    return kb(*rows)


def fmt_dt(v) -> str:
    return v.astimezone(TASHKENT).strftime("%Y-%m-%d %H:%M") if v else "—"


async def home(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, uid: int, message=None, new=False):
    await state.set_state(None)
    s = await deps.db.settings()
    running = await deps.store.bc_running()
    text = (
        "🛠 <b>Admin panel</b> — @xosting_webhook_bot\n\n"
        f"Texnik rejim: <b>{'yoqilgan' if s.get('maintenance') else 'oʻchirilgan'}</b>\n"
        f"Majburiy obuna: <b>{'yoqilgan' if s.get('channels_required') else 'oʻchirilgan'}</b>\n"
        + (f"📣 Xabar yuborilmoqda (#{running})\n" if running else "")
    )
    await show(bot, state, chat_id, text, home_kb(deps.is_owner(uid)), message, new)


@router.message(Command("panel"))
async def panel(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await home(bot, state, message.chat.id, deps, message.from_user.id, new=True)


@router.callback_query(F.data == "ad:home")
async def to_home(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    await home(bot, state, cq.message.chat.id, deps, cq.from_user.id, cq.message)


@router.callback_query(F.data == "ad:close")
async def close(cq: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cq.answer()
    await state.set_state(None)
    await safe_delete(bot, cq.message.chat.id, cq.message.message_id)
    await state.update_data(panel=None)


# ---------------------------------------------------------------------- statistics
OP_NAMES = {"set": "setWebhook", "del": "deleteWebhook", "me": "getMe", "info": "getWebhookInfo"}


@router.callback_query(F.data == "ad:stats")
async def stats(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    s = await deps.db.stats()
    lines = [
        "📊 <b>Statistika</b> (Toshkent vaqti)\n",
        f"👥 Jami foydalanuvchilar: <b>{s['total']}</b>",
        f"🆕 Yangi: bugun <b>{s['new_today']}</b> · 7 kun <b>{s['new_week']}</b> · 30 kun <b>{s['new_month']}</b>",
        f"🟢 Faol: bugun <b>{s['active_today']}</b> · 7 kun <b>{s['active_week']}</b> · 30 kun <b>{s['active_month']}</b>",
        f"⛔️ Admin bloklagan: <b>{s['blocked']}</b> · Botni bloklagan: <b>{s['bot_blocked']}</b>",
        f"💾 Token saqlaydiganlar: <b>{s['savers']}</b> · Saqlangan botlar: <b>{s['saved_bots']}</b>",
        "",
        "⚙️ <b>Amallar</b> (bugun / 7 kun / 30 kun · 30 kunlik muvaffaqiyat)",
    ]
    tot = ok = 0
    for o in s["ops"]:
        rate = f"{100 * o['ok_month'] / o['month']:.0f}%" if o["month"] else "—"
        lines.append(f"• {OP_NAMES.get(o['op'], o['op'])}: {o['today']} / {o['week']} / {o['month']} · ✅ {rate}")
        tot, ok = tot + o["total"], ok + o["ok_total"]
    if not s["ops"]:
        lines.append("Hali amallar yoʻq.")
    if tot:
        lines += [
            "",
            f"Jami: <b>{tot}</b> · muvaffaqiyatli <b>{100 * ok / tot:.1f}%</b> · xato <b>{100 * (tot - ok) / tot:.1f}%</b>",
        ]
    lines.append(f"\n🕒 {datetime.now(TASHKENT).strftime('%H:%M:%S')}")
    await show(bot, state, cq.message.chat.id, "\n".join(lines),
               kb([cb("🔄 Yangilash", "ad:stats")], back()), cq.message)  # fmt: skip


# ---------------------------------------------------------------------- users
@router.callback_query(F.data == "ad:users")
async def users(cq: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cq.answer()
    await state.set_state(A.user_search)
    await show(bot, state, cq.message.chat.id, "👥 Foydalanuvchi ID yoki @username yuboring:", kb(back()), cq.message)


async def user_card(bot: Bot, state: FSMContext, chat_id: int, deps: Deps, uid: int, message=None) -> None:
    u = await deps.db.get_user(uid)
    if not u:
        await show(bot, state, chat_id, "Topilmadi. Boshqa ID yoki @username yuboring:", kb(back()), message)
        return
    n_ops = await deps.db.user_ops_count(uid)
    n_bots = len(await deps.db.list_bots(uid))
    is_adm = await deps.is_admin(uid)
    text = (
        "👤 <b>Foydalanuvchi</b>\n\n"
        f"ID: <code>{u.id}</code>\n"
        f"Username: {('@' + escape(u.username)) if u.username else '—'}\n"
        f"Ism: {escape(' '.join(x for x in (u.first_name, u.last_name) if x) or '—')}\n"
        f"Til: {u.lang or '—'}\n"
        f"Roʻyxatdan oʻtgan: {fmt_dt(u.created_at)}\n"
        f"Oxirgi faollik: {fmt_dt(u.last_seen)}\n"
        f"Amallar: {n_ops} · Saqlangan botlar: {n_bots}\n"
        f"Holat: {'⛔️ bloklangan' if u.blocked else '✅ faol'}{' · botni bloklagan' if u.bot_blocked else ''}"
        f"{' · 👮 admin' if is_adm else ''}"
    )
    rows = []
    if not is_adm:
        rows.append([cb("✅ Blokdan chiqarish", f"ad:uu:{u.id}") if u.blocked else cb("⛔️ Bloklash", f"ad:ub:{u.id}")])
    rows.append([cb("🔎 Boshqa foydalanuvchi", "ad:users")])
    rows.append(back())
    await state.set_state(None)
    await show(bot, state, chat_id, text, kb(*rows), message)


@router.message(A.user_search)
async def user_search(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    q = (message.text or "").strip()
    await safe_delete(bot, message.chat.id, message.message_id)
    u = await deps.db.find_user(q) if q else None
    if not u:
        await show(
            bot, state, message.chat.id, f"«{escape(q[:64])}» topilmadi. Boshqa ID yoki @username yuboring:", kb(back())
        )
        return
    await user_card(bot, state, message.chat.id, deps, u.id)


@router.callback_query(F.data.regexp(r"^ad:u[bu]:-?\d+$"))
async def user_block(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    uid = int(cq.data.split(":")[2])
    if await deps.is_admin(uid):
        await cq.answer("Adminni bloklab boʻlmaydi", show_alert=True)
        return
    await deps.db.set_blocked(uid, cq.data.startswith("ad:ub"))
    await cq.answer("Saqlandi")
    await user_card(bot, state, cq.message.chat.id, deps, uid, cq.message)


# ---------------------------------------------------------------------- broadcast
@router.callback_query(F.data == "ad:bc")
async def bc_start(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    running = await deps.store.bc_running()
    if running:
        await show(bot, state, cq.message.chat.id, f"📣 #{running} hali yuborilmoqda. Tugashini kuting yoki bekor qiling.",
                   kb([cb("⏹ Bekor qilish", f"ad:bcx:{running}")], back()), cq.message)  # fmt: skip
        return
    await state.set_state(A.bc_content)
    await state.update_data(bc=None)
    await show(bot, state, cq.message.chat.id,
               "📣 <b>Xabar yuborish</b>\n\nYuboriladigan xabarni joʻnating: matn, rasm yoki video (izoh bilan boʻlishi mumkin).",
               kb(back()), cq.message)  # fmt: skip


@router.message(A.bc_content)
async def bc_content(message: Message, state: FSMContext, bot: Bot) -> None:
    if not (message.text or message.photo or message.video):
        await show(bot, state, message.chat.id, "Faqat matn, rasm yoki video. Qayta yuboring:", kb(back()))
        return
    if contains_token(message.text) or contains_token(message.caption):
        await show(
            bot,
            state,
            message.chat.id,
            "Xabarda bot tokeniga oʻxshash matn bor — yuborilmaydi. Boshqa xabar:",
            kb(back()),
        )
        return
    await state.update_data(bc={"chat": message.chat.id, "mid": message.message_id, "buttons": []})
    await state.set_state(A.bc_buttons)
    await show(bot, state, message.chat.id,
               "🔘 <b>Tugmalar</b> (ixtiyoriy)\n\nHar qatorga bitta qator tugma:\n<code>Matn | https://link</code>\n"
               "Bir qatorda bir nechta: <code>A | https://a.uz ;; B | https://b.uz</code>",
               kb([cb("⏭ Tugmasiz", "ad:bcskip")], back()), new=True)  # fmt: skip


async def bc_preview(bot: Bot, state: FSMContext, chat_id: int, deps: Deps) -> None:
    bc = (await state.get_data()).get("bc")
    markup = buttons_markup(bc["buttons"])
    try:
        await bot.copy_message(chat_id, bc["chat"], bc["mid"], reply_markup=markup)
    except TelegramAPIError as e:
        await show(bot, state, chat_id, f"Koʻrib chiqishda xato: <code>{escape(str(e))}</code>", kb(back()), new=True)
        return
    n = len(await deps.db.broadcast_targets())
    await state.set_state(None)
    await show(bot, state, chat_id, f"👆 Koʻrinishi shunday.\n\n<b>{n}</b> ta foydalanuvchiga yuborilsinmi?",
               kb([cb("✅ Yuborish", "ad:bcgo")], [cb("✏️ Qaytadan", "ad:bc")], back()), new=True)  # fmt: skip


@router.message(A.bc_buttons)
async def bc_buttons(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    rows, err = parse_buttons(message.text or "")
    if err:
        await show(bot, state, message.chat.id, f"⚠️ {escape(err)}\n\nQayta yuboring yoki «Tugmasiz»ni bosing.",
                   kb([cb("⏭ Tugmasiz", "ad:bcskip")], back()))  # fmt: skip
        return
    data = await state.get_data()
    bc = data["bc"]
    bc["buttons"] = rows
    await state.update_data(bc=bc)
    await bc_preview(bot, state, message.chat.id, deps)


@router.callback_query(F.data == "ad:bcskip")
async def bc_skip(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    if not (await state.get_data()).get("bc"):
        await home(bot, state, cq.message.chat.id, deps, cq.from_user.id, cq.message)
        return
    await bc_preview(bot, state, cq.message.chat.id, deps)


@router.callback_query(F.data == "ad:bcgo")
async def bc_go(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    bc = (await state.get_data()).get("bc")
    if not bc:
        await cq.answer("Eskirgan", show_alert=True)
        return
    targets = await deps.db.broadcast_targets()
    bid = await deps.db.bc_create(cq.from_user.id, len(targets))
    if not await deps.store.bc_lock(bid):
        await deps.db.bc_update(bid, 0, 0, 0, "rejected")
        await cq.answer("Boshqa xabar yuborilmoqda", show_alert=True)
        return
    await cq.answer("Boshlandi")
    await state.update_data(bc=None)
    progress = await bot.send_message(cq.message.chat.id, f"📣 #{bid}: 0 / {len(targets)}",
                                      reply_markup=kb([cb("⏹ Bekor qilish", f"ad:bcx:{bid}")]))  # fmt: skip
    task = asyncio.create_task(run_broadcast(bot, deps, bid, bc, targets, cq.message.chat.id, progress.message_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@router.callback_query(F.data.regexp(r"^ad:bcx:\d+$"))
async def bc_cancel(cq: CallbackQuery, deps: Deps) -> None:
    await deps.store.bc_cancel(int(cq.data.rsplit(":", 1)[1]))
    await cq.answer("Bekor qilinmoqda…")


# ---------------------------------------------------------------------- mandatory channels
async def channels_screen(bot, state, chat_id, deps: Deps, message=None):
    s = await deps.db.settings()
    chans = await deps.db.channels()
    on = s.get("channels_required")
    text = f"📢 <b>Majburiy obuna</b>: <b>{'yoqilgan' if on else 'oʻchirilgan'}</b>\n\n"
    text += (
        "\n".join(
            f"• {escape(c['title'] or '')} {('@' + escape(c['username'])) if c['username'] else ''} (<code>{c['chat_id']}</code>)"
            for c in chans
        )
        or "Kanallar yoʻq."
    )
    rows = [[cb("⛔️ Oʻchirish" if on else "✅ Yoqish", "ad:chtg")]]
    rows += [[cb(f"🗑 {c['title'] or c['chat_id']}", f"ad:chrm:{c['chat_id']}")] for c in chans]
    rows += [[cb("➕ Kanal qoʻshish", "ad:chadd")], back()]
    await show(bot, state, chat_id, text, kb(*rows), message)


@router.callback_query(F.data == "ad:ch")
async def channels(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    await channels_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data == "ad:chtg")
async def channels_toggle(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    s = await deps.db.settings()
    if not s.get("channels_required") and not await deps.db.channels():
        await cq.answer("Avval kanal qoʻshing", show_alert=True)
        return
    await deps.db.set_setting("channels_required", not s.get("channels_required"))
    await deps.store.clear_sub_cache()
    await cq.answer("Saqlandi")
    await channels_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data.regexp(r"^ad:chrm:-?\d+$"))
async def channels_remove(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await deps.db.remove_channel(int(cq.data.rsplit(":", 1)[1]))
    if not await deps.db.channels():
        await deps.db.set_setting("channels_required", False)
    await deps.store.clear_sub_cache()
    await cq.answer("Oʻchirildi")
    await channels_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data == "ad:chadd")
async def channels_add(cq: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cq.answer()
    await state.set_state(A.channel_add)
    await show(bot, state, cq.message.chat.id,
               "Kanal @username, ID (-100…), t.me havolasini yuboring yoki kanaldan postni forward qiling.\n"
               "Avval botni kanalga <b>admin</b> qilib qoʻshing — aks holda aʼzolikni tekshira olmaydi.",
               kb(back("ad:ch")), cq.message)  # fmt: skip


@router.message(A.channel_add)
async def channels_add_got(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    raw = (message.text or "").strip()
    origin = message.forward_origin
    await safe_delete(bot, message.chat.id, message.message_id)
    ref: int | str = raw
    tail = raw.split("t.me/", 1)[1].strip("/") if "t.me/" in raw else None
    if origin is not None and getattr(origin, "chat", None) is not None:
        ref = origin.chat.id  # a post forwarded from the channel
    elif tail is not None and (tail.startswith("+") or tail.startswith("joinchat")):
        await show(bot, state, message.chat.id,
                   "⚠️ Taklif havolasidan kanalni aniqlab boʻlmaydi. Kanaldan istalgan postni shu yerga "
                   "forward qiling yoki kanal ID sini (-100…) yuboring:", kb(back("ad:ch")))  # fmt: skip
        return
    elif tail is not None:
        ref = "@" + tail.split("/")[0]
    elif raw.lstrip("-").isdigit():
        ref = int(raw)
    elif not raw.startswith("@"):
        ref = "@" + raw
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_chat_member(chat.id, deps.bot_id)
    except TelegramAPIError as e:
        await show(bot, state, message.chat.id, f"⚠️ Kanal topilmadi yoki bot unda yoʻq: <code>{escape(str(e))}</code>\nQayta yuboring:",
                   kb(back("ad:ch")))  # fmt: skip
        return
    if me.status not in ("administrator", "creator"):
        await show(
            bot,
            state,
            message.chat.id,
            "⚠️ Bot bu kanalda admin emas. Botni admin qiling va qayta yuboring:",
            kb(back("ad:ch")),
        )
        return
    link = chat.invite_link
    if not chat.username and not link:
        try:
            link = await bot.export_chat_invite_link(chat.id)
        except TelegramAPIError:
            link = None
    await deps.db.add_channel(chat.id, chat.title or "", chat.username, link, message.from_user.id)
    await deps.store.clear_sub_cache()
    await state.set_state(None)
    await channels_screen(bot, state, message.chat.id, deps)


# ---------------------------------------------------------------------- settings
RATE_PRESETS = [20, 30, 60, 120, 240]
BURST_PRESETS = [5, 10, 15, 25, 40]


async def settings_screen(bot, state, chat_id, deps: Deps, message=None):
    s = await deps.db.settings()
    w = s.get("welcome")
    text = (
        "⚙️ <b>Sozlamalar</b>\n\n"
        f"🛠 Texnik rejim: <b>{'yoqilgan' if s.get('maintenance') else 'oʻchirilgan'}</b>\n"
        f"⏱ Limit: <b>{s.get('rate_per_min')}</b> ta soʻrov/daqiqa, 5 soniyada <b>{s.get('burst_per_5s')}</b> ta\n"
        f"👋 Salomlashish matni: {'oʻzgartirilgan' if w else 'standart'}\n"
        f"📢 Promo matn: {escape(str(s.get('promo'))[:200]) if s.get('promo') else 'yoʻq'}"
    )
    rate = int(s.get("rate_per_min") or 60)
    burst = int(s.get("burst_per_5s") or 15)
    rows = [
        [cb("🛠 Texnik rejimni " + ("oʻchirish" if s.get("maintenance") else "yoqish"), "ad:mt")],
        [cb(("• " if n == rate else "") + f"{n}/daq", f"ad:rl:{n}") for n in RATE_PRESETS],
        [cb(("• " if n == burst else "") + f"{n}/5s", f"ad:rb:{n}") for n in BURST_PRESETS],
        [cb("👋 Salomlashish matni", "ad:wl"), cb("↩️ Standart", "ad:wlr")],
        [cb("📢 Promo matn", "ad:pr"), cb("🚫 Promoni olib tashlash", "ad:prr")],
        back(),
    ]
    await show(bot, state, chat_id, text, kb(*rows), message)


@router.callback_query(F.data == "ad:set")
async def settings(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    await state.set_state(None)
    await settings_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data == "ad:mt")
async def maintenance(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    s = await deps.db.settings()
    await deps.db.set_setting("maintenance", not s.get("maintenance"))
    await cq.answer("Saqlandi")
    await settings_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data.regexp(r"^ad:r[lb]:\d+$"))
async def rate(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    n = int(cq.data.rsplit(":", 1)[1])
    if cq.data.startswith("ad:rl:") and n in RATE_PRESETS:
        await deps.db.set_setting("rate_per_min", n)
    elif cq.data.startswith("ad:rb:") and n in BURST_PRESETS:
        await deps.db.set_setting("burst_per_5s", n)
    await cq.answer("Saqlandi")
    await settings_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.callback_query(F.data.in_({"ad:wl", "ad:pr"}))
async def ask_text(cq: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await cq.answer()
    if cq.data == "ad:wl":
        await state.set_state(A.welcome)
        prompt = ("👋 Yangi salomlashish matnini yuboring (HTML mumkin: &lt;b&gt;, &lt;i&gt;, &lt;a&gt;).\n"
                  "Har til uchun alohida: qatorlarni <code>uz:</code>, <code>ru:</code>, <code>en:</code> bilan boshlang.")  # fmt: skip
    else:
        await state.set_state(A.promo)
        prompt = "📢 Promo matnni yuboring (natijalar va menyu ostida chiqadi, HTML mumkin):"
    await show(bot, state, cq.message.chat.id, prompt, kb(back("ad:set")), cq.message)


def parse_welcome(text: str) -> dict | str:
    parts: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        head = line[:3].lower()
        if head in ("uz:", "ru:", "en:"):
            cur = head[:2]
            parts[cur] = [line[3:].lstrip()]
        elif cur:
            parts[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in parts.items()} if parts else text.strip()


async def _check_html(bot: Bot, chat_id: int, text: str) -> str | None:
    """Sends the text once to the admin to prove Telegram accepts the HTML."""
    try:
        m = await bot.send_message(chat_id, text)
        await safe_delete(bot, chat_id, m.message_id)
        return None
    except TelegramAPIError as e:
        return str(e)


@router.message(A.welcome)
@router.message(A.promo)
async def got_text(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    text = message.html_text if message.text else ""
    await safe_delete(bot, message.chat.id, message.message_id)
    which = "welcome" if await state.get_state() == A.welcome.state else "promo"
    limit = 3000 if which == "welcome" else 1000  # promo is appended to results: keep room for them
    if not text or len(text) > limit:
        await show(bot, state, message.chat.id, f"Matn boʻsh yoki juda uzun ({limit} belgigacha). Qayta yuboring:",
                   kb(back("ad:set")))  # fmt: skip
        return
    value = parse_welcome(text) if which == "welcome" else text
    for sample in value.values() if isinstance(value, dict) else [value]:
        err = await _check_html(bot, message.chat.id, sample)
        if err:
            await show(
                bot,
                state,
                message.chat.id,
                f"⚠️ HTML xato: <code>{escape(err)}</code>\nQayta yuboring:",
                kb(back("ad:set")),
            )
            return
    await deps.db.set_setting(which, value)
    await state.set_state(None)
    await settings_screen(bot, state, message.chat.id, deps)


@router.callback_query(F.data.in_({"ad:wlr", "ad:prr"}))
async def reset_text(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await deps.db.set_setting("welcome" if cq.data == "ad:wlr" else "promo", None)
    await cq.answer("Saqlandi")
    await settings_screen(bot, state, cq.message.chat.id, deps, cq.message)


# ---------------------------------------------------------------------- error log
@router.callback_query(F.data == "ad:err")
async def errors(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await cq.answer()
    rows = await deps.db.recent_errors(15)
    if not rows:
        text = "🧾 <b>Xatolar</b>\n\nXatolar yoʻq. ✅"
    else:
        text = "🧾 <b>Oxirgi xatolar</b> (tokenlar olib tashlangan)\n\n" + "\n\n".join(_err_line(r) for r in rows)
    text = text[:4000]
    await show(bot, state, cq.message.chat.id, text,
               kb([cb("🔄 Yangilash", "ad:err"), cb("🗑 Tozalash", "ad:errc")], back()), cq.message)  # fmt: skip


def _err_line(r) -> str:
    who = f" · user {r['user_id']}" if r["user_id"] else ""
    return f"<b>{fmt_dt(r['created_at'])}</b> · {escape(r['place'])}{who}\n<code>{escape(r['message'][:300])}</code>"


@router.callback_query(F.data == "ad:errc")
async def errors_clear(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    await deps.db.clear_errors()
    await errors(cq, state, bot, deps)


# ---------------------------------------------------------------------- CSV export
def _cell(v: Any) -> str:
    s = (
        ""
        if v is None
        else (v.astimezone(TASHKENT).strftime("%Y-%m-%d %H:%M:%S") if isinstance(v, datetime) else str(v))
    )
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s  # no spreadsheet formulas


@router.callback_query(F.data == "ad:csv")
async def export_csv(cq: CallbackQuery, bot: Bot, deps: Deps) -> None:
    await cq.answer("Tayyorlanmoqda…")
    rows = await deps.db.users_csv_rows()
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["id", "username", "first_name", "last_name", "lang", "created_at", "last_seen", "blocked",
            "bot_blocked", "save_tokens", "ops", "saved_bots"]  # fmt: skip
    w.writerow(cols)
    for r in rows:
        w.writerow([_cell(r[c]) for c in cols])
    name = f"webhook-bot-users-{datetime.now(TASHKENT):%Y%m%d-%H%M}.csv"
    await bot.send_document(cq.message.chat.id, BufferedInputFile(("﻿" + buf.getvalue()).encode(), filename=name),
                            caption=f"👥 {len(rows)} ta foydalanuvchi (tokenlarsiz)")  # fmt: skip


# ---------------------------------------------------------------------- admins (owner only)
async def admins_screen(bot, state, chat_id, deps: Deps, message=None):
    ids = await deps.db.admin_ids()
    lines = [f"👑 Ega: <code>{deps.cfg.owner_id}</code>"]
    rows = []
    for i in ids:
        u = await deps.db.get_user(i)
        name = f"@{u.username}" if u and u.username else (u.first_name if u and u.first_name else "")
        lines.append(f"👮 <code>{i}</code> {escape(name or '')}")
        rows.append([cb(f"🗑 {i}", f"ad:admrm:{i}")])
    rows += [[cb("➕ Admin qoʻshish", "ad:admadd")], back()]
    await show(bot, state, chat_id, "👮 <b>Adminlar</b>\n\n" + "\n".join(lines), kb(*rows), message)


@router.callback_query(F.data.startswith("ad:adm"))
async def admins(cq: CallbackQuery, state: FSMContext, bot: Bot, deps: Deps) -> None:
    if not deps.is_owner(cq.from_user.id):
        await cq.answer("Faqat bot egasi uchun", show_alert=True)
        return
    await cq.answer()
    if cq.data == "ad:admadd":
        await state.set_state(A.admin_add)
        await show(
            bot,
            state,
            cq.message.chat.id,
            "Yangi adminning Telegram ID raqamini yuboring:",
            kb(back("ad:adm")),
            cq.message,
        )
        return
    if cq.data.startswith("ad:admrm:"):
        try:
            uid = int(cq.data.rsplit(":", 1)[1])
        except ValueError:
            uid = None
        if uid:
            await deps.db.remove_admin(uid)
            from ..main import set_commands_for

            await set_commands_for(bot, uid, admin=False)
    await admins_screen(bot, state, cq.message.chat.id, deps, cq.message)


@router.message(A.admin_add)
async def admin_add(message: Message, state: FSMContext, bot: Bot, deps: Deps) -> None:
    raw = (message.text or "").strip()
    await safe_delete(bot, message.chat.id, message.message_id)
    if not deps.is_owner(message.from_user.id):
        await state.set_state(None)
        return
    if not raw.isdigit() or int(raw) == deps.cfg.owner_id:
        await show(bot, state, message.chat.id, "Raqamli Telegram ID yuboring:", kb(back("ad:adm")))
        return
    await deps.db.add_admin(int(raw), message.from_user.id)
    await state.set_state(None)
    from ..main import set_commands_for  # late import: avoids a cycle

    await set_commands_for(bot, int(raw), admin=True)
    await admins_screen(bot, state, message.chat.id, deps)
