"""Formatting helpers for the Uzbek business notifications (Telegram HTML)."""

from __future__ import annotations

import html
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils.dateparse import parse_datetime

TASHKENT = ZoneInfo("Asia/Tashkent")


def esc(value) -> str:
    """Escape anything that came from a user or the database for Telegram HTML."""
    return html.escape("" if value is None else str(value), quote=False)


def money(amount, currency: str = "UZS") -> str:
    """``1234567.00`` -> ``1 234 567 so'm`` (tiyin shown only when present)."""
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return esc(amount)
    whole = f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"
    unit = "so'm" if currency in ("", "UZS") else esc(currency)
    return f"{whole.replace(',', ' ')} {unit}"


def to_local(value: datetime | str | None) -> datetime | None:
    if isinstance(value, str):
        value = parse_datetime(value)
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("UTC"))
    return value.astimezone(TASHKENT)


def when(value: datetime | str | None) -> str:
    """Tashkent time, e.g. ``02.12.2026 21:07``."""
    local = to_local(value)
    return local.strftime("%d.%m.%Y %H:%M") if local else "—"


def admin_link(path: str, label: str = "Admin panelda ochish") -> str:
    base = settings.NOTICE_ADMIN_URL.rstrip("/")
    return f'🔗 <a href="{esc(base + path)}">{esc(label)}</a>'


def yes_no(flag) -> str:
    return "✅ ha" if flag else "❌ yo'q"


METHODS = {
    "checkout": "CHECKOUT.UZ",
    "payme": "Payme",
    "click": "Click",
    "uzum": "Uzum",
    "paynet": "Paynet",
    "humo": "HUMO karta",
    "uzcard": "Uzcard",
    "visa": "Visa",
    "ton": "TON",
    "balance": "Balans",
    "manual": "Qo'lda (xodim)",
}
CHANNELS = {
    "online": "onlayn to'lov",
    "manual": "chek bilan o'tkazma",
    "auto": "karta o'tkazmasi (avto)",
}
DEPARTMENTS = {
    "technical": "Texnik",
    "billing": "Hisob-kitob",
    "sales": "Savdo",
    "general": "Umumiy",
    "abuse": "Shikoyat (abuse)",
}
PRIORITIES = {
    "low": "🟢 past",
    "normal": "🔵 oddiy",
    "high": "🟠 yuqori",
    "urgent": "🔴 shoshilinch",
}
SERVICE_TYPES = {"hosting": "Hosting", "domain": "Domen", "vps": "VPS", "ssl": "SSL"}
ROLES = {"admin": "Administrator", "staff": "Xodim", "customer": "Mijoz"}


def label(table: dict[str, str], key) -> str:
    return esc(table.get(str(key), key or "—"))


def months(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    return {1: "1 oy", 12: "1 yil", 24: "2 yil", 36: "3 yil"}.get(n, f"{n} oy")
