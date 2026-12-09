"""Billing domain logic.

Views and Celery tasks stay thin; every state transition lives here, runs in
a transaction and emits a domain event once the transaction commits.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.events import publish_event

from .models import (
    Invoice,
    InvoiceLine,
    InvoiceSequence,
    Payment,
    Plan,
    ServiceType,
    Subscription,
)

logger = logging.getLogger(__name__)


class BillingError(Exception):
    """A business rule was violated (mapped to HTTP 409 by the API layer)."""


@dataclass(frozen=True)
class PaymentResult:
    payment: Payment
    created: bool


def next_invoice_number(now: datetime) -> str:
    sequence, _ = InvoiceSequence.objects.select_for_update().get_or_create(year=now.year)
    sequence.last_value += 1
    sequence.save(update_fields=["last_value"])
    return f"INV-{now.year}-{sequence.last_value:06d}"


def _period_end(start: datetime, months: int) -> datetime:
    return start + relativedelta(months=months)


def _invoice_payload(invoice: Invoice) -> dict:
    return {
        "invoice_id": str(invoice.id),
        "number": invoice.number,
        "total": str(invoice.total),
        "currency": invoice.currency,
        "due_at": invoice.due_at.isoformat(),
        "subscription_id": str(invoice.subscription_id) if invoice.subscription_id else None,
    }


def _issue_invoice(
    subscription: Subscription,
    *,
    kind: str,
    now: datetime,
    period_start: datetime | None,
    due_at: datetime,
) -> Invoice:
    plan = subscription.plan
    months = subscription.period_months
    try:
        # a renewal invoice charges the zone's renewal price
        op = (
            "renew"
            if kind == Invoice.Kind.RENEWAL and plan.service_type == ServiceType.DOMAIN
            else None
        )
        price = plan.price_for(months, subscription.resource_ref, op)
    except ValueError as exc:
        raise BillingError(str(exc)) from exc
    invoice = Invoice.objects.create(
        number=next_invoice_number(now),
        user_id=subscription.user_id,
        subscription=subscription,
        kind=kind,
        currency=plan.currency,
        total=price,
        period_start=period_start,
        period_end=_period_end(period_start, months) if period_start else None,
        issued_at=now,
        due_at=due_at,
    )
    description = f"{plan.name} — {months} month(s)"
    if subscription.resource_ref:
        description += f" — {subscription.resource_ref}"
    InvoiceLine.objects.create(
        invoice=invoice,
        description=description,
        quantity=1,
        unit_price=price,
        amount=price,
    )
    publish_event(
        "invoice.created", user_id=str(invoice.user_id), payload=_invoice_payload(invoice)
    )
    return invoice


@transaction.atomic
def subscribe(
    user_id: str,
    plan: Plan,
    *,
    period_months: int | None = None,
    resource_ref: str = "",
) -> tuple[Subscription, Invoice]:
    if not plan.is_active:
        raise BillingError("This plan is no longer available.")
    months = period_months or plan.period_months
    if months not in plan.billing_periods:
        raise BillingError(f"This plan cannot be billed every {months} month(s).")
    if plan.service_type == ServiceType.DOMAIN:
        if not resource_ref:
            raise BillingError("A domain order needs the domain name.")
        try:
            plan.price_for(months, resource_ref)
        except ValueError as exc:
            raise BillingError(str(exc)) from exc
    now = timezone.now()
    subscription = Subscription.objects.create(
        user_id=user_id, plan=plan, period_months=months, resource_ref=resource_ref
    )
    invoice = _issue_invoice(
        subscription,
        kind=Invoice.Kind.NEW,
        now=now,
        period_start=None,  # the period starts when the invoice is paid
        due_at=now + timedelta(days=settings.BILLING_INVOICE_DUE_DAYS),
    )
    publish_event(
        "subscription.created",
        user_id=str(user_id),
        payload={
            "subscription_id": str(subscription.id),
            "plan_code": plan.code,
            "plan_name": plan.name,
            "service_type": plan.service_type,
            "period_months": months,
            "resource_ref": resource_ref,
            "invoice_number": invoice.number,
            "total": str(invoice.total),
            "currency": invoice.currency,
        },
    )
    logger.info(
        "subscription created",
        extra={"subscription_id": str(subscription.id), "plan": plan.code},
    )
    return subscription, invoice


@transaction.atomic
def record_payment(
    invoice_id: str,
    *,
    amount: Decimal,
    provider: str,
    idempotency_key: str,
    provider_transaction_id: str = "",
    recorded_by: str | None = None,
) -> PaymentResult:
    """Apply a payment to an invoice. Safe to retry with the same idempotency key."""
    existing = Payment.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        if str(existing.invoice_id) != str(invoice_id):
            raise BillingError("Idempotency key was already used for another invoice.")
        return PaymentResult(existing, created=False)

    # of=("self",): the subscription join is an outer join (nullable FK), which
    # PostgreSQL refuses to lock; only the invoice row needs the lock.
    invoice = (
        Invoice.objects.select_for_update(of=("self",))
        .select_related("subscription__plan")
        .get(pk=invoice_id)
    )
    if invoice.status not in Invoice.PAYABLE_STATUSES:
        raise BillingError(f"Invoice is {invoice.status} and cannot be paid.")
    if amount != invoice.total:
        raise BillingError(f"Amount must equal the invoice total ({invoice.total}).")

    now = timezone.now()
    payment = Payment.objects.create(
        invoice=invoice,
        user_id=invoice.user_id,
        amount=amount,
        currency=invoice.currency,
        provider=provider,
        provider_transaction_id=provider_transaction_id,
        idempotency_key=idempotency_key,
        recorded_by=recorded_by,
    )
    invoice.status = Invoice.Status.PAID
    invoice.paid_at = now
    invoice.save(update_fields=["status", "paid_at", "updated_at"])
    publish_event("invoice.paid", user_id=str(invoice.user_id), payload=_invoice_payload(invoice))

    if invoice.kind == Invoice.Kind.CHANGE:
        from . import plan_change  # local import: plan_change builds on this module

        plan_change.apply_paid_change(invoice, now)
    elif invoice.subscription is not None:
        _apply_paid_period(invoice, now)
    elif invoice.kind == Invoice.Kind.TOPUP:
        from . import wallet  # local import: wallet builds on this module

        wallet.settle_topup(invoice, now=now)
    return PaymentResult(payment, created=True)


def _apply_paid_period(invoice: Invoice, now: datetime) -> None:
    subscription = Subscription.objects.select_for_update().get(pk=invoice.subscription_id)
    plan = subscription.plan
    was_active = subscription.status == Subscription.Status.ACTIVE
    was_provisioned = subscription.current_period_start is not None

    start = invoice.period_start or now
    if subscription.current_period_end and subscription.current_period_end > start:
        start = subscription.current_period_end
    if not was_provisioned:
        subscription.current_period_start = start
    subscription.current_period_end = _period_end(start, subscription.period_months)
    subscription.status = Subscription.Status.ACTIVE
    subscription.is_trial = False  # a paid period turns a trial into a normal subscription
    subscription.save()

    payload = {
        "subscription_id": str(subscription.id),
        "plan_code": plan.code,
        "service_type": plan.service_type,
        "resource_ref": subscription.resource_ref,  # hosting: the domain to host
        "current_period_end": subscription.current_period_end.isoformat(),
    }
    if not was_provisioned:
        event_type = "subscription.activated"
    elif not was_active:
        event_type = "subscription.reactivated"
    else:
        event_type = "subscription.renewed"
    publish_event(event_type, user_id=str(subscription.user_id), payload=payload)


@transaction.atomic
def cancel_subscription(subscription_id: str) -> Subscription:
    subscription = Subscription.objects.select_for_update().get(pk=subscription_id)
    if subscription.status == Subscription.Status.CANCELLED:
        return subscription

    now = timezone.now()
    subscription.auto_renew = False
    subscription.cancelled_at = now
    if subscription.status == Subscription.Status.PENDING:
        subscription.status = Subscription.Status.CANCELLED
    # Active subscriptions keep running until the paid period ends.
    subscription.save()
    subscription.invoices.filter(status__in=Invoice.PAYABLE_STATUSES).update(
        status=Invoice.Status.VOID, updated_at=now
    )
    publish_event(
        "subscription.cancelled",
        user_id=str(subscription.user_id),
        payload={"subscription_id": str(subscription.id), "status": subscription.status},
    )
    return subscription


@transaction.atomic
def end_subscription(subscription_id: str, *, reason: str) -> Subscription | None:
    """Stop a subscription now: its service is gone (e.g. staff terminated the hosting).

    Unlike ``cancel_subscription`` (which runs to the end of the paid period) nothing is
    left to renew or pay: the customer is never charged for it again.
    """
    subscription = Subscription.objects.select_for_update().filter(pk=subscription_id).first()
    if subscription is None:
        return None
    now = timezone.now()
    voided = subscription.invoices.filter(status__in=Invoice.PAYABLE_STATUSES).update(
        status=Invoice.Status.VOID, updated_at=now
    )
    if subscription.status == Subscription.Status.CANCELLED and not voided:
        return subscription
    subscription.status = Subscription.Status.CANCELLED
    subscription.auto_renew = False
    subscription.cancelled_at = subscription.cancelled_at or now
    subscription.pending_plan = None
    subscription.save()
    publish_event(
        "subscription.cancelled",
        user_id=str(subscription.user_id),
        payload={
            "subscription_id": str(subscription.id),
            "status": subscription.status,
            "reason": reason,
        },
    )
    logger.info(
        "subscription ended", extra={"subscription_id": str(subscription.id), "reason": reason}
    )
    return subscription


TRIAL_MAX_DAYS = 30


class TrialNotAvailable(BillingError):
    """``str(exc)`` is the reason code of :func:`trial_status`."""


@transaction.atomic
def grant_trial(
    user_id: str,
    plan: Plan,
    *,
    hours: int,
    resource_ref: str = "",
    period_months: int | None = None,
) -> Subscription:
    """Give a customer the service for ``hours`` without paying (staff decision).

    No invoice is issued for the trial. The service is provisioned as for a paid order
    (``subscription.activated``); ``end_trials`` suspends it when the time is up.
    """
    if not plan.is_active:
        raise BillingError("This plan is no longer available.")
    if plan.service_type != ServiceType.HOSTING:
        raise BillingError("Only hosting plans can be tried for free.")
    if not 1 <= hours <= TRIAL_MAX_DAYS * 24:
        raise BillingError(f"A trial lasts 1 to {TRIAL_MAX_DAYS * 24} hours.")
    if Subscription.objects.filter(user_id=user_id, is_trial=True).exists():
        raise BillingError("This customer already has a trial.")
    months = period_months or plan.period_months
    if months not in plan.billing_periods:
        raise BillingError(f"This plan cannot be billed every {months} month(s).")
    now = timezone.now()
    subscription = Subscription.objects.create(
        user_id=user_id,
        plan=plan,
        period_months=months,
        resource_ref=resource_ref,
        status=Subscription.Status.ACTIVE,
        is_trial=True,
        current_period_start=now,
        current_period_end=now + timedelta(hours=hours),
    )
    publish_event(
        "subscription.activated",
        user_id=str(user_id),
        payload={
            "subscription_id": str(subscription.id),
            "plan_code": plan.code,
            "service_type": plan.service_type,
            "resource_ref": resource_ref,
            "current_period_end": subscription.current_period_end.isoformat(),
            "trial": True,
        },
    )
    publish_event(
        "subscription.trial_started",
        user_id=str(user_id),
        payload={
            "subscription_id": str(subscription.id),
            "plan_code": plan.code,
            "plan_name": plan.name,
            "hours": hours,
            "trial_ends_at": subscription.current_period_end.isoformat(),
        },
    )
    logger.info(
        "trial granted",
        extra={"subscription_id": str(subscription.id), "plan": plan.code, "hours": hours},
    )
    return subscription


def trial_status(user_id: str, *, email_verified: bool = True) -> tuple[bool, str]:
    """Can this customer start the free trial themselves? (eligible, reason code)

    Reasons: ``ok``, ``off`` (disabled), ``used`` (this account already had a trial),
    ``customer`` (already has or had hosting), ``busy`` (today's limit reached),
    ``verify`` (the e-mail address must be confirmed first).
    """
    if settings.TRIAL_SELF_SERVICE_HOURS <= 0:
        return False, "off"
    mine = Subscription.objects.filter(user_id=user_id)
    if mine.filter(is_trial=True).exists():
        return False, "used"
    if (
        mine.filter(plan__service_type=ServiceType.HOSTING)
        .exclude(status=Subscription.Status.PENDING)
        # an order cancelled before it ever started (never paid) is not hosting they had
        .exclude(status=Subscription.Status.CANCELLED, current_period_start__isnull=True)
        .exists()
    ):
        return False, "customer"
    since = timezone.now() - timedelta(days=1)
    started = Subscription.objects.filter(is_trial=True, created_at__gte=since).count()
    if started >= settings.TRIAL_DAILY_LIMIT:
        return False, "busy"
    if not email_verified:
        return False, "verify"
    return True, "ok"


@transaction.atomic
def start_trial(
    user_id: str,
    plan: Plan,
    *,
    period_months: int | None = None,
    resource_ref: str = "",
    email_verified: bool = True,
) -> Subscription:
    """The customer's own free trial of a hosting plan (first hosting order only)."""
    # serialise trial starts of one customer (double clicks, two tabs)
    list(Subscription.objects.select_for_update().filter(user_id=user_id))
    eligible, reason = trial_status(user_id, email_verified=email_verified)
    if not eligible:
        raise TrialNotAvailable(reason)
    # an unpaid order of the same plan is replaced by the trial
    for old in Subscription.objects.filter(
        user_id=user_id,
        plan__service_type=ServiceType.HOSTING,
        status=Subscription.Status.PENDING,
    ):
        cancel_subscription(str(old.id))
    return grant_trial(
        user_id,
        plan,
        hours=settings.TRIAL_SELF_SERVICE_HOURS,
        resource_ref=resource_ref,
        period_months=period_months,
    )


def end_trials(now: datetime | None = None) -> int:
    """Suspend trials whose time is up and issue their first invoice.

    Paying that invoice reactivates the same account (files kept) for a full period
    from the payment; the customer may instead order another plan.
    """
    now = now or timezone.now()
    ended = 0
    ids = list(
        Subscription.objects.filter(
            is_trial=True, status=Subscription.Status.ACTIVE, current_period_end__lte=now
        ).values_list("pk", flat=True)
    )
    for pk in ids:
        with transaction.atomic():
            subscription = (
                Subscription.objects.select_for_update()
                .select_related("plan")
                .filter(pk=pk, is_trial=True, status=Subscription.Status.ACTIVE)
                .first()
            )
            if subscription is None:  # paid or handled meanwhile
                continue
            subscription.status = Subscription.Status.SUSPENDED
            subscription.save(update_fields=["status", "updated_at"])
            invoice = subscription.invoices.filter(status__in=Invoice.PAYABLE_STATUSES).first()
            if invoice is None:
                invoice = _issue_invoice(
                    subscription,
                    kind=Invoice.Kind.RENEWAL,
                    now=now,
                    period_start=None,  # the paid period starts at payment
                    due_at=now + timedelta(days=settings.BILLING_INVOICE_DUE_DAYS),
                )
            # one notice: "your trial ended, pay this invoice or choose another plan"
            publish_event(
                "subscription.suspended",
                user_id=str(subscription.user_id),
                payload={
                    **_invoice_payload(invoice),
                    "subscription_id": str(subscription.id),
                    "resource_ref": subscription.resource_ref,
                    "reason": "trial_ended",
                    "plan_name": subscription.plan.name,
                },
            )
            ended += 1
    if ended:
        logger.info("trials ended", extra={"count": ended})
    return ended


def generate_renewal_invoices(now: datetime | None = None) -> int:
    """Issue renewal invoices for subscriptions whose period ends soon."""
    now = now or timezone.now()
    horizon = now + timedelta(days=settings.BILLING_RENEWAL_LEAD_DAYS)
    candidates = Subscription.objects.filter(
        status__in=[Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE],
        auto_renew=True,
        is_trial=False,  # a trial's first invoice is issued when it ends (end_trials)
        current_period_end__lte=horizon,
    ).select_related("plan")

    created = 0
    for subscription in candidates.iterator():
        with transaction.atomic():
            already_issued = subscription.invoices.filter(
                kind=Invoice.Kind.RENEWAL, period_start=subscription.current_period_end
            ).exclude(status=Invoice.Status.VOID)
            if already_issued.exists():
                continue
            _issue_invoice(
                subscription,
                kind=Invoice.Kind.RENEWAL,
                now=now,
                period_start=subscription.current_period_end,
                due_at=subscription.current_period_end,
            )
            created += 1
    logger.info("renewal invoices generated", extra={"count": created})
    return created


def process_overdue_invoices(now: datetime | None = None) -> dict[str, int]:
    """Mark unpaid invoices overdue and suspend services after the grace period."""
    now = now or timezone.now()
    grace_deadline = now - timedelta(days=settings.BILLING_SUSPEND_GRACE_DAYS)
    stats = {"overdue": 0, "suspended": 0}

    with transaction.atomic():
        newly_overdue = list(
            Invoice.objects.select_for_update(of=("self",))
            .filter(status=Invoice.Status.OPEN, due_at__lt=now)
            .exclude(kind__in=[Invoice.Kind.TOPUP, Invoice.Kind.CHANGE])
            .select_related("subscription")
        )
        for invoice in newly_overdue:
            invoice.status = Invoice.Status.OVERDUE
            invoice.save(update_fields=["status", "updated_at"])
            publish_event(
                "invoice.overdue", user_id=str(invoice.user_id), payload=_invoice_payload(invoice)
            )
            if invoice.subscription and invoice.subscription.status == Subscription.Status.ACTIVE:
                Subscription.objects.filter(pk=invoice.subscription_id).update(
                    status=Subscription.Status.PAST_DUE, updated_at=now
                )
        stats["overdue"] = len(newly_overdue)

    with transaction.atomic():
        # PostgreSQL rejects FOR UPDATE with DISTINCT, so lock the rows by id.
        overdue_ids = Subscription.objects.filter(
            status=Subscription.Status.PAST_DUE,
            invoices__status=Invoice.Status.OVERDUE,
            invoices__due_at__lt=grace_deadline,
        ).values("pk")
        to_suspend = Subscription.objects.select_for_update().filter(
            pk__in=overdue_ids, status=Subscription.Status.PAST_DUE
        )
        for subscription in to_suspend:
            subscription.status = Subscription.Status.SUSPENDED
            subscription.save(update_fields=["status", "updated_at"])
            publish_event(
                "subscription.suspended",
                user_id=str(subscription.user_id),
                payload={
                    "subscription_id": str(subscription.id),
                    "resource_ref": subscription.resource_ref,
                },
            )
            stats["suspended"] += 1

    logger.info("overdue invoices processed", extra=stats)
    return stats


def expire_stale_topups(now: datetime | None = None) -> int:
    """Void unpaid online top-ups past their due date and close their deposits."""
    from .models import Deposit

    now = now or timezone.now()
    expired = 0
    with transaction.atomic():
        stale = Invoice.objects.select_for_update().filter(
            kind=Invoice.Kind.TOPUP, status=Invoice.Status.OPEN, due_at__lt=now
        )
        for invoice in stale:
            invoice.status = Invoice.Status.VOID
            invoice.save(update_fields=["status", "updated_at"])
            Deposit.objects.filter(invoice=invoice, status=Deposit.Status.PENDING).update(
                status=Deposit.Status.REJECTED,
                reject_reason="Payment was not completed in time.",
                reviewed_at=now,
                updated_at=now,
            )
            expired += 1
    if expired:
        logger.info("stale top-ups expired", extra={"count": expired})
    return expired


def expire_cancelled_subscriptions(now: datetime | None = None) -> int:
    now = now or timezone.now()
    expired = 0
    with transaction.atomic():
        due = Subscription.objects.select_for_update().filter(
            status=Subscription.Status.ACTIVE, auto_renew=False, current_period_end__lte=now
        )
        for subscription in due:
            subscription.status = Subscription.Status.CANCELLED
            subscription.save(update_fields=["status", "updated_at"])
            publish_event(
                "subscription.expired",
                user_id=str(subscription.user_id),
                payload={
                    "subscription_id": str(subscription.id),
                    "resource_ref": subscription.resource_ref,
                },
            )
            expired += 1
    return expired
