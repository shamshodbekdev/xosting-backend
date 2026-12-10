"""Domain events -> Uzbek Telegram texts for staff (@Xosting_Notice_bot).

Every value that a customer or the database supplied goes through ``esc``. A renderer
returns ``None`` when the event needs no notice; it raises ``customers.LookupFailed``
(or a database error) when the notice should be retried later.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal

from django.conf import settings

from apps.billing.models import Deposit, Invoice, Subscription, Wallet, WalletTransaction

from . import customers, ip_registry
from .fmt import (
    CHANNELS,
    DEPARTMENTS,
    METHODS,
    PRIORITIES,
    ROLES,
    SERVICE_TYPES,
    admin_link,
    esc,
    label,
    money,
    months,
    when,
    yes_no,
)

logger = logging.getLogger(__name__)

Event = dict  # {"id", "type", "user_id", "occurred_at", "payload"}

PAGES = {
    "customers": "/dashboard/customers",
    "payments": "/dashboard/payments",
    "support": "/dashboard/support",
    "orders": "/dashboard/orders",
    "invoices": "/dashboard/invoices",
    "admins": "/dashboard/admins",
    "dashboard": "/dashboard",
}

SYSTEM_REASONS = {
    "The transfer was not received in time.": "O'tkazma belgilangan vaqtda kelmadi.",
    "The payment could not be started.": "To'lov tizimi to'lovni ochib bera olmadi.",
    "Payment was not completed in time.": "To'lov vaqtida yakunlanmadi.",
}


def _customer_lines(customer: customers.Customer) -> list[str]:
    if not customer.found:
        return [
            "👤 Mijoz: <i>topilmadi</i>"
            + (f" (<code>{esc(customer.user_id)}</code>)" if customer.user_id else "")
        ]
    lines = [f"👤 Mijoz: <b>{esc(customer.full_name or '—')}</b>"]
    if customer.email:
        lines.append(f"📧 {esc(customer.email)}")
    if customer.phone:
        lines.append(f"📞 {esc(customer.phone)}")
    return lines


def _is_large(amount) -> bool:
    return Decimal(str(amount)) > settings.NOTICE_LARGE_DEPOSIT


def _large_banner(amount) -> list[str]:
    if not _is_large(amount):
        return []
    return [f"💎 <b>KATTA TO'LOV</b> ({money(settings.NOTICE_LARGE_DEPOSIT)} dan yuqori)"]


def _deposit(evt: Event) -> Deposit | None:
    deposit_id = evt["payload"].get("deposit_id")
    deposit = (
        Deposit.objects.select_related("invoice").filter(pk=deposit_id).first()
        if deposit_id
        else None
    )
    if deposit is None:
        logger.warning("notice: deposit not found", extra={"deposit_id": deposit_id})
    return deposit


def _method(deposit: Deposit) -> str:
    text = label(METHODS, deposit.method)
    if deposit.channel in CHANNELS:
        text += f" ({CHANNELS[deposit.channel]})"
    return text


def _numbers(deposit: Deposit) -> str:
    text = f"<code>{esc(deposit.number)}</code>"
    if deposit.invoice_id:
        text += f", hisob-faktura <code>{esc(deposit.invoice.number)}</code>"
    return text


# ------------------------------------------------------------- test accounts ---

# example.com is reserved (RFC 2606) and never a real mailbox: these are the accounts the
# automated tests (deploy/tests/*.sh) create. Nothing they do is announced to staff.
TEST_EMAIL_DOMAIN = "@example.com"


class SkipNotice(Exception):
    """The event belongs to a test account: no notice."""


def _is_test_email(email: str | None) -> bool:
    return bool(email) and email.strip().lower().endswith(TEST_EMAIL_DOMAIN)


def _customer(user_id: str | None) -> customers.Customer:
    customer = customers.lookup(user_id)
    if _is_test_email(customer.email):
        raise SkipNotice
    return customer


# ----------------------------------------------------------------- customers ---


def user_registered(evt: Event) -> str:
    p = evt["payload"]
    name = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
    lines = [
        "🆕 <b>Yangi ro'yxatdan o'tish</b>",
        "",
        f"👤 Ism: <b>{esc(name or '—')}</b>",
        f"📧 Email: {esc(p.get('email', '—'))}",
        f"📞 Telefon: {esc(p.get('phone') or '—')}",
        f"🕒 Vaqt: {when(p.get('registered_at') or evt.get('occurred_at'))}",
        f"✉️ Email tasdiqlangan: {yes_no(p.get('email_verified'))}",
    ]
    if p.get("by_staff"):
        lines.append("🛠 Hisobni xodim yaratdi")
    lines += ["", admin_link(PAGES["customers"], "Mijozlar ro'yxati")]
    return "\n".join(lines)


# ------------------------------------------------------------------ payments ---


def deposit_approved(evt: Event) -> str | None:
    deposit = _deposit(evt)
    if deposit is None:
        return None
    customer = _customer(str(deposit.user_id))
    entry = WalletTransaction.objects.filter(deposit=deposit).first()
    if entry is not None:
        balance = entry.balance_after
    else:
        wallet = Wallet.objects.filter(user_id=deposit.user_id).first()
        balance = wallet.balance if wallet else Decimal("0")
    lines = [
        *_large_banner(deposit.amount),
        "✅ <b>Hisob to'ldirildi</b>",
        "",
        *_customer_lines(customer),
        f"💰 Summa: <b>{money(deposit.amount, deposit.currency)}</b>",
        f"💳 Usul: {_method(deposit)}",
        f"🕒 Vaqt: {when(deposit.reviewed_at or evt.get('occurred_at'))}",
        f"🏦 Yangi balans: <b>{money(balance, deposit.currency)}</b>",
        f"🧾 Raqam: {_numbers(deposit)}",
        "",
        admin_link(PAGES["payments"], "To'lovlar"),
    ]
    return "\n".join(lines)


def deposit_created(evt: Event) -> str | None:
    """Only top-ups a person must check: a transfer with an uploaded receipt."""
    deposit = _deposit(evt)
    if deposit is None or deposit.channel != Deposit.Channel.MANUAL:
        return None
    if deposit.status != Deposit.Status.PENDING:
        return None  # already reviewed before the notice went out
    customer = _customer(str(deposit.user_id))
    lines = [
        *_large_banner(deposit.amount),
        "🧾 <b>Yangi chek tasdiqlashni kutyapti</b>",
        "",
        *_customer_lines(customer),
        f"💰 Summa: <b>{money(deposit.amount, deposit.currency)}</b>",
        f"💳 Usul: {_method(deposit)}",
    ]
    if deposit.payer_account:
        lines.append(f"💳 Yuboruvchi: <code>{esc(deposit.payer_account)}</code>")
    if deposit.comment:
        lines.append(f"💬 Izoh: {esc(deposit.comment)}")
    lines += [
        f"🕒 Vaqt: {when(deposit.created_at)}",
        f"🧾 Raqam: {_numbers(deposit)}",
        "",
        "Chekni tekshiring va tasdiqlang yoki rad eting.",
        admin_link(PAGES["payments"], "To'lovlar → tasdiqlash"),
    ]
    return "\n".join(lines)


def _deposit_closed(evt: Event, title: str, *, hint: str = "") -> str | None:
    deposit = _deposit(evt)
    if deposit is None:
        return None
    customer = _customer(str(deposit.user_id))
    reason = deposit.reject_reason or evt["payload"].get("reject_reason", "")
    lines = [
        title,
        "",
        *_customer_lines(customer),
        f"💰 Summa: <b>{money(deposit.amount, deposit.currency)}</b>",
        f"💳 Usul: {_method(deposit)}",
        f"🕒 Vaqt: {when(deposit.reviewed_at or evt.get('occurred_at'))}",
        f"🧾 Raqam: {_numbers(deposit)}",
        f"📝 Sabab: {esc(SYSTEM_REASONS.get(reason, reason) or '—')}",
    ]
    if hint:
        lines += ["", hint]
    lines += ["", admin_link(PAGES["payments"], "To'lovlar")]
    return "\n".join(lines)


def deposit_rejected(evt: Event) -> str | None:
    return _deposit_closed(evt, "❌ <b>To'lov rad etildi</b>")


def deposit_failed(evt: Event) -> str | None:
    return _deposit_closed(evt, "⚠️ <b>To'lov amalga oshmadi</b>")


def deposit_expired(evt: Event) -> str | None:
    return _deposit_closed(
        evt,
        "⌛ <b>HUMO to'lov muddati o'tdi</b>",
        hint="Bot o'tkazmani aniqlamadi. Mijoz pul yuborgan bo'lsa, bank ilovasida "
        "tekshirib qo'lda tasdiqlang.",
    )


def wallet_adjusted(evt: Event) -> str:
    """A staff member changed a customer's balance by hand: always worth a look."""
    p = evt["payload"]
    customer = _customer(evt.get("user_id"))
    amount = Decimal(str(p.get("amount") or "0"))
    currency = p.get("currency", "UZS")
    credit = amount > 0
    lines = [
        *(_large_banner(amount) if credit else []),
        "➕ <b>Balans qo'lda to'ldirildi</b>" if credit else "➖ <b>Balansdan qo'lda yechildi</b>",
        "",
        *_customer_lines(customer),
        f"💰 Summa: <b>{'+' if credit else '−'}{money(abs(amount), currency)}</b>",
        f"📝 Sabab: {esc(p.get('reason') or '—')}",
        f"🏦 Yangi balans: <b>{money(p.get('balance_after'), currency)}</b>",
        f"✍️ Kim: {esc(p.get('staff_email') or '—')}",
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        admin_link(PAGES["customers"], "Mijozlar"),
    ]
    return "\n".join(lines)


def card_transfer_unmatched(evt: Event) -> str:
    p = evt["payload"]
    lines = [
        "🤖 <b>HUMO o'tkazma hech bir to'lovga mos kelmadi</b>",
        "",
        f"💰 Summa: <b>{money(p.get('amount'), p.get('currency', 'UZS'))}</b>",
        f"💳 Karta: <code>*{esc(p.get('card_last4', '????'))}</code>",
        f"🕒 Kelgan vaqt: {when(p.get('received_at') or evt.get('occurred_at'))}",
        "",
        "O'tkazmani tegishli to'lov arizasiga biriktiring (HUMO bo'limi).",
        admin_link(PAGES["payments"], "To'lovlar"),
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------- support ---


def _ticket_head(evt: Event, title: str, customer: customers.Customer) -> list[str]:
    p = evt["payload"]
    return [
        title,
        "",
        f"🎫 Tiket: <b>#{esc(p.get('number') or str(p.get('ticket_id', ''))[:8].upper())}</b>",
        f"📌 Mavzu: <b>{esc(p.get('subject', '—'))}</b>",
        f"🏷 Bo'lim: {label(DEPARTMENTS, p.get('department'))}",
        f"⚡️ Muhimlik: {label(PRIORITIES, p.get('priority'))}",
        *_customer_lines(customer),
    ]


def ticket_created(evt: Event) -> str | None:
    customer = _customer(evt.get("user_id"))
    lines = _ticket_head(evt, "🆘 <b>Yangi tiket</b>", customer)
    lines += [
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        "<b>Matn:</b>",
        f"<blockquote>{esc(evt['payload'].get('body', ''))}</blockquote>",
        "",
        admin_link(PAGES["support"], "Tiketga javob berish"),
    ]
    return "\n".join(lines)


def ticket_customer_replied(evt: Event) -> str | None:
    p = evt["payload"]
    customer = _customer(evt.get("user_id"))
    lines = [
        "💬 <b>Mijoz tiketga javob yozdi</b>",
        "",
        f"🎫 Tiket: <b>#{esc(p.get('number') or str(p.get('ticket_id', ''))[:8].upper())}</b>"
        f" — {esc(p.get('subject', ''))}",
        *_customer_lines(customer),
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        f"<blockquote>{esc(p.get('body', ''))}</blockquote>",
        "",
        admin_link(PAGES["support"], "Tiketga javob berish"),
    ]
    return "\n".join(lines)


# -------------------------------------------------------------------- orders ---


def _subscription(evt: Event) -> Subscription | None:
    sub_id = evt["payload"].get("subscription_id")
    if not sub_id:
        return None
    return Subscription.objects.select_related("plan").filter(pk=sub_id).first()


def _order_lines(evt: Event, sub: Subscription | None) -> list[str]:
    p = evt["payload"]
    customer = _customer(evt.get("user_id"))
    lines = list(_customer_lines(customer))
    if sub is not None:
        plan = sub.plan
        lines += [
            f"📦 Tarif: <b>{esc(plan.name)}</b> ({label(SERVICE_TYPES, plan.service_type)})",
            f"⏱ Muddat: {months(sub.period_months)}",
        ]
        if sub.resource_ref:
            lines.append(f"🌐 Resurs: <code>{esc(sub.resource_ref)}</code>")
    else:
        if p.get("plan_code"):
            lines.append(f"📦 Tarif: <code>{esc(p['plan_code'])}</code>")
        if p.get("resource_ref"):
            lines.append(f"🌐 Resurs: <code>{esc(p['resource_ref'])}</code>")
    return lines


def subscription_created(evt: Event) -> str:
    p = evt["payload"]
    sub = _subscription(evt)
    lines = ["🛒 <b>Yangi buyurtma</b>", "", *_order_lines(evt, sub)]
    if p.get("total"):
        lines.append(f"💰 Narx: <b>{money(p['total'], p.get('currency', 'UZS'))}</b>")
    if p.get("invoice_number"):
        lines.append(f"🧾 Hisob-faktura: <code>{esc(p['invoice_number'])}</code>")
    lines += [
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        admin_link(PAGES["orders"], "Buyurtmalar"),
    ]
    return "\n".join(lines)


def subscription_activated(evt: Event) -> str:
    sub = _subscription(evt)
    if evt["type"] == "subscription.reactivated":
        title = "🔄 <b>Xizmat qayta faollashtirildi</b>"
    elif evt["payload"].get("trial"):
        title = "🎁 <b>Bepul sinov faollashtirildi</b> (to'lovsiz)"
    else:
        title = "🚀 <b>Buyurtma faollashtirildi</b>"
    lines = [title, "", *_order_lines(evt, sub)]
    end = evt["payload"].get("current_period_end") or (sub and sub.current_period_end)
    lines += [
        f"📅 Amal qiladi: {when(end)} gacha",
        "",
        admin_link(PAGES["orders"], "Buyurtmalar"),
    ]
    return "\n".join(lines)


def subscription_plan_changed(evt: Event) -> str:
    p = evt["payload"]
    sub = _subscription(evt)
    lines = [
        "🔀 <b>Tarif o'zgartirildi</b>",
        "",
        *_order_lines(evt, sub),
        f"↩️ Avvalgi tarif: <code>{esc(p.get('old_plan_code') or '—')}</code>",
        f"↪️ Yangi tarif: <code>{esc(p.get('new_plan_code') or p.get('plan_code') or '—')}</code>",
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        admin_link(PAGES["orders"], "Buyurtmalar"),
    ]
    return "\n".join(lines)


def subscription_cancelled(evt: Event) -> str:
    sub = _subscription(evt)
    status = evt["payload"].get("status")
    note = (
        "To'langan muddat tugaguncha ishlaydi, keyin o'chadi."
        if status == "active"
        else "To'lanmagan buyurtma bekor qilindi."
    )
    lines = [
        "🚫 <b>Buyurtma bekor qilindi</b>",
        "",
        *_order_lines(evt, sub),
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        f"ℹ️ {note}",
        "",
        admin_link(PAGES["orders"], "Buyurtmalar"),
    ]
    return "\n".join(lines)


def subscription_suspended(evt: Event) -> str:
    sub = _subscription(evt)
    trial = evt["payload"].get("reason") == "trial_ended"
    lines = [
        "⏰ <b>Bepul sinov muddati tugadi, xizmat to'xtatildi</b>"
        if trial
        else "⛔️ <b>Xizmat to'lov qilinmagani uchun to'xtatildi</b>",
        "",
        *_order_lines(evt, sub),
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        admin_link(PAGES["orders"], "Buyurtmalar"),
    ]
    return "\n".join(lines)


def invoice_overdue(evt: Event) -> str:
    p = evt["payload"]
    customer = _customer(evt.get("user_id"))
    invoice = (
        Invoice.objects.filter(pk=p.get("invoice_id")).first() if p.get("invoice_id") else None
    )
    lines = [
        "⏰ <b>Hisob-faktura muddati o'tdi</b>",
        "",
        *_customer_lines(customer),
        f"🧾 Hisob-faktura: <code>{esc(p.get('number', '—'))}</code>",
        f"💰 Summa: <b>{money(p.get('total', 0), p.get('currency', 'UZS'))}</b>",
        f"📅 To'lov muddati: {when(p.get('due_at'))}",
    ]
    if invoice is not None and invoice.subscription_id:
        sub = Subscription.objects.select_related("plan").filter(pk=invoice.subscription_id).first()
        if sub is not None:
            ref = f" — <code>{esc(sub.resource_ref)}</code>" if sub.resource_ref else ""
            lines.append(f"📦 Xizmat: {esc(sub.plan.name)}{ref}")
    lines += [
        f"⏳ {settings.BILLING_SUSPEND_GRACE_DAYS} kun ichida to'lanmasa xizmat to'xtatiladi.",
        "",
        admin_link(PAGES["invoices"], "Hisob-fakturalar"),
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ security ---


def staff_logged_in(evt: Event) -> str | None:
    p = evt["payload"]
    ip = p.get("ip") or ""
    if not ip or not ip_registry.remember(evt.get("user_id") or p.get("email", ""), ip):
        return None  # a known address: no notice
    lines = [
        "🔐 <b>Admin panelga yangi IP manzildan kirildi</b>",
        "",
        f"👤 {esc(p.get('full_name') or '—')} ({label(ROLES, p.get('role'))})",
        f"📧 {esc(p.get('email', '—'))}",
        f"🌍 IP: <code>{esc(ip)}</code>",
        f"🖥 Brauzer: {esc((p.get('user_agent') or '—')[:200])}",
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        "Bu siz bo'lmasangiz, parolni darhol almashtiring va sessiyalarni yoping.",
        admin_link(PAGES["admins"], "Administratorlar"),
    ]
    return "\n".join(lines)


def staff_created(evt: Event) -> str:
    p = evt["payload"]
    title = (
        "🛡 <b>Foydalanuvchiga xodim/admin huquqi berildi</b>"
        if p.get("promoted")
        else "🛡 <b>Yangi administrator yaratildi</b>"
    )
    lines = [
        title,
        "",
        f"👤 {esc(p.get('full_name') or '—')}",
        f"📧 {esc(p.get('email', '—'))}",
        f"🎖 Rol: <b>{label(ROLES, p.get('role'))}</b>",
        f"✍️ Kim tomonidan: {esc(p.get('actor_email') or '—')}",
        f"🕒 Vaqt: {when(evt.get('occurred_at'))}",
        "",
        "Bu kutilmagan bo'lsa, darhol tekshiring.",
        admin_link(PAGES["admins"], "Administratorlar"),
    ]
    return "\n".join(lines)


RENDERERS: dict[str, Callable[[Event], str | None]] = {
    "user.registered": user_registered,
    "deposit.created": deposit_created,
    "deposit.approved": deposit_approved,
    "deposit.rejected": deposit_rejected,
    "deposit.failed": deposit_failed,
    "deposit.expired": deposit_expired,
    "card_transfer.unmatched": card_transfer_unmatched,
    "wallet.adjusted": wallet_adjusted,
    "support.ticket.created": ticket_created,
    "support.ticket.customer_replied": ticket_customer_replied,
    "subscription.created": subscription_created,
    "subscription.activated": subscription_activated,
    "subscription.reactivated": subscription_activated,
    "subscription.plan_changed": subscription_plan_changed,
    "subscription.cancelled": subscription_cancelled,
    "subscription.suspended": subscription_suspended,
    "invoice.overdue": invoice_overdue,
    "staff.logged_in": staff_logged_in,
    "staff.created": staff_created,
}


def render(evt: Event) -> str | None:
    renderer = RENDERERS.get(evt.get("type", ""))
    if renderer is None:
        return None
    payload = evt.get("payload") or {}
    # registrations and staff events carry the address; the rest resolve it in _customer
    if _is_test_email(payload.get("email")) or _is_test_email(payload.get("actor_email")):
        return None
    try:
        return renderer(evt)
    except SkipNotice:
        return None
