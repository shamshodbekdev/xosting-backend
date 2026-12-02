"""Daily business summary (09:00 Tashkent, for the previous day)."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

import requests
from django.conf import settings
from django.db.models import Count, Sum

from apps.billing.models import Deposit, Invoice, Payment, Subscription

from .fmt import METHODS, TASHKENT, admin_link, esc, label, money
from .render import PAGES

logger = logging.getLogger(__name__)

WEEKDAYS = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]


def window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=TASHKENT)
    return start, start + timedelta(days=1)


def _internal(base_url: str, path: str, params: dict | None = None) -> dict | None:
    try:
        response = requests.get(
            f"{base_url.rstrip('/')}{path}",
            params=params,
            headers={"X-Internal-Token": settings.INTERNAL_API_TOKEN},
            timeout=settings.NOTICE_HTTP_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("summary: %s%s unavailable (%s)", base_url, path, type(exc).__name__)
        return None


def collect(day: date) -> dict:
    start, end = window(day)
    deposits = Deposit.objects.filter(
        status=Deposit.Status.APPROVED, reviewed_at__gte=start, reviewed_at__lt=end
    )
    revenue = deposits.aggregate(total=Sum("amount"), count=Count("id"))
    by_method = list(
        deposits.values("method")
        .annotate(total=Sum("amount"), count=Count("id"))
        .order_by("-total")
    )
    sales = (
        Payment.objects.filter(created_at__gte=start, created_at__lt=end, status="succeeded")
        .exclude(invoice__kind=Invoice.Kind.TOPUP)
        .aggregate(total=Sum("amount"), count=Count("id"))
    )
    auth = _internal(
        settings.AUTH_SERVICE_URL,
        "/internal/v1/stats",
        {"since": start.isoformat(), "until": end.isoformat()},
    )
    support = _internal(settings.SUPPORT_SERVICE_URL, "/internal/v1/stats")
    return {
        "day": day,
        "registrations": auth.get("registrations") if auth else None,
        "registrations_verified": auth.get("registrations_verified") if auth else None,
        "customers_total": auth.get("customers_total") if auth else None,
        "revenue": revenue["total"] or 0,
        "revenue_count": revenue["count"] or 0,
        "by_method": by_method,
        "sales": sales["total"] or 0,
        "sales_count": sales["count"] or 0,
        "orders_new": Subscription.objects.filter(
            created_at__gte=start, created_at__lt=end
        ).count(),
        "orders_activated": Subscription.objects.filter(
            current_period_start__gte=start, current_period_start__lt=end
        ).count(),
        "orders_cancelled": Subscription.objects.filter(
            cancelled_at__gte=start, cancelled_at__lt=end
        ).count(),
        "orders_active": Subscription.objects.filter(status=Subscription.Status.ACTIVE).count(),
        "overdue_invoices": Invoice.objects.filter(status=Invoice.Status.OVERDUE).count(),
        "receipts_waiting": Deposit.objects.filter(
            channel=Deposit.Channel.MANUAL, status=Deposit.Status.PENDING
        ).count(),
        "open_tickets": support.get("open_tickets") if support else None,
        "tickets_awaiting_staff": support.get("awaiting_staff") if support else None,
    }


def _n(value) -> str:
    return "—" if value is None else esc(value)


def render(data: dict) -> str:
    day: date = data["day"]
    lines = [
        f"📊 <b>Kunlik hisobot — {day:%d.%m.%Y}</b> ({WEEKDAYS[day.weekday()]})",
        "",
        "👥 <b>Mijozlar</b>",
        f"• Yangi ro'yxatdan o'tganlar: <b>{_n(data['registrations'])}</b>"
        + (
            f" (email tasdiqlagan: {_n(data['registrations_verified'])})"
            if data["registrations"]
            else ""
        ),
        f"• Jami mijozlar: {_n(data['customers_total'])}",
        "",
        "💰 <b>Tushum</b>",
        f"• Hisob to'ldirishlar: <b>{money(data['revenue'])}</b> ({data['revenue_count']} ta)",
    ]
    for row in data["by_method"]:
        lines.append(
            f"   ◦ {label(METHODS, row['method'])}: {money(row['total'])} ({row['count']} ta)"
        )
    lines += [
        f"• Xizmatlar uchun to'lovlar: {money(data['sales'])} ({data['sales_count']} ta)",
        "",
        "🛒 <b>Buyurtmalar</b>",
        f"• Yangi: <b>{data['orders_new']}</b>",
        f"• Faollashtirilgan: {data['orders_activated']}",
        f"• Bekor qilingan: {data['orders_cancelled']}",
        f"• Hozir faol xizmatlar: {data['orders_active']}",
        f"• Muddati o'tgan hisob-fakturalar: {data['overdue_invoices']}",
        "",
        "🎫 <b>Qo'llab-quvvatlash</b>",
        f"• Ochiq tiketlar: <b>{_n(data['open_tickets'])}</b>"
        + (
            f" (javob kutayotgan: {_n(data['tickets_awaiting_staff'])})"
            if data["open_tickets"]
            else ""
        ),
        f"• Tasdiq kutayotgan cheklar: {data['receipts_waiting']}",
        "",
        admin_link(PAGES["dashboard"], "Boshqaruv paneli"),
    ]
    return "\n".join(lines)
