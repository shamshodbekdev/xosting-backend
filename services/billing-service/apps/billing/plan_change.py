"""Changing a subscription's plan (upgrade or downgrade) with proration.

The customer pays only for the difference over the days left in the paid period:

    share  = time left / length of the period
    amount = (new period price - old period price) * share   (whole sums)

* amount > 0 (upgrade): a ``change`` invoice for the amount. The subscription keeps its
  plan until that invoice is paid (``pending_plan``); then it switches. Unpaid, the
  invoice simply expires: it never makes the subscription past due.
* amount <= 0 (downgrade): the plan switches at once and the difference is credited
  to the customer's balance.

The period end never moves. Open renewal invoices at the old price are voided when the
plan switches; the nightly run issues them again at the new price.

Hosting: before any change hosting-service checks (internal API) that what the account
uses now fits the new plan's limits (disk, sites, mailboxes, databases...). If it does
not, the change is refused with the list of problems. When the switch happens
``subscription.plan_changed`` tells hosting-service to move the panel account.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import requests
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.events import publish_event

from .models import Invoice, InvoiceLine, Plan, ServiceType, Subscription, WalletTransaction
from .services import BillingError, _invoice_payload, next_invoice_number

logger = logging.getLogger(__name__)


class PlanDoesNotFit(BillingError):
    """A downgrade would leave the hosting account over the new plan's limits."""

    def __init__(self, problems: list[dict]):
        self.problems = problems
        super().__init__("The hosting account uses more than the new plan allows.")


@dataclass(frozen=True)
class Quote:
    direction: str  # "upgrade" | "downgrade"
    amount: Decimal  # > 0: to pay now; < 0: credited to the balance
    old_price: Decimal
    new_price: Decimal
    days_left: int
    period_end: datetime
    problems: list[dict] = field(default_factory=list)

    @property
    def fits(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {
            "direction": self.direction,
            "amount": str(self.amount),
            "old_price": str(self.old_price),
            "new_price": str(self.new_price),
            "days_left": self.days_left,
            "period_end": self.period_end.isoformat(),
            "fits": self.fits,
            "problems": self.problems,
        }


def _validate(subscription: Subscription, plan: Plan) -> None:
    current = subscription.plan
    if subscription.status != Subscription.Status.ACTIVE:
        raise BillingError("Only an active subscription can change its plan.")
    if not subscription.auto_renew:
        raise BillingError("This subscription is cancelled; it cannot change its plan.")
    if plan.pk == current.pk:
        raise BillingError("The subscription is already on this plan.")
    if not plan.is_active:
        raise BillingError("This plan is no longer available.")
    if plan.service_type != current.service_type or plan.service_type == ServiceType.DOMAIN:
        raise BillingError("The plan can only be changed to another plan of the same service.")
    if plan.currency != current.currency:
        raise BillingError("The new plan is priced in another currency.")
    if subscription.period_months not in plan.billing_periods:
        raise BillingError(
            f"The new plan cannot be billed every {subscription.period_months} month(s)."
        )
    if not subscription.current_period_end:
        raise BillingError("The subscription has no paid period yet.")


def quote(subscription: Subscription, plan: Plan, now: datetime | None = None) -> Quote:
    now = now or timezone.now()
    _validate(subscription, plan)
    end = subscription.current_period_end
    start = end - relativedelta(months=subscription.period_months)
    if end <= now:
        raise BillingError("The paid period has ended; renew the subscription first.")
    # whole days, as the customer sees them ("31 days left"): a started day counts in full,
    # so the price difference does not drift by a few so'm every minute
    days_left = math.ceil((end - now).total_seconds() / 86400)
    period_days = round((end - start).total_seconds() / 86400)
    share = min(Decimal(days_left) / Decimal(period_days), Decimal(1))
    old_price = subscription.plan.price_for(subscription.period_months)
    new_price = plan.price_for(subscription.period_months)
    amount = ((new_price - old_price) * share).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return Quote(
        direction="upgrade" if new_price > old_price else "downgrade",
        amount=amount,
        old_price=old_price,
        new_price=new_price,
        days_left=days_left,
        period_end=end,
    )


# plan features set by the panel preset (deploy/ispmanager/plans.tsv), not by staff in billing
HOSTING_LIMIT_FEATURES = (
    "disk_gb",
    "inodes",
    "sites",
    "mailboxes",
    "databases",
    "cpu_percent",
    "ram_mb",
)


def hosting_plan_exists(code: str) -> bool:
    """Has hosting-service a panel preset to create accounts on hosting plan ``code``."""
    try:
        response = requests.get(
            f"{settings.HOSTING_SERVICE_URL.rstrip('/')}/internal/v1/hosting/plans/{code}",
            headers={"X-Internal-Token": settings.INTERNAL_API_TOKEN},
            timeout=settings.PLAN_CHANGE_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.warning("plan preset check failed", extra={"error": type(exc).__name__})
        return False
    return response.status_code == 200


def hosting_fit(subscription: Subscription, plan: Plan) -> list[dict]:
    """Ask hosting-service what the account uses beyond ``plan``'s limits ([] = fits)."""
    if plan.service_type != ServiceType.HOSTING:
        return []
    try:
        response = requests.get(
            f"{settings.HOSTING_SERVICE_URL.rstrip('/')}"
            f"/internal/v1/hosting/subscriptions/{subscription.pk}/plan-fit",
            params={"plan_code": plan.code},
            headers={"X-Internal-Token": settings.INTERNAL_API_TOKEN},
            timeout=settings.PLAN_CHANGE_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        logger.warning("plan fit check failed", extra={"error": type(exc).__name__})
        raise BillingError("The hosting account cannot be checked right now; try again.") from exc
    if response.status_code == 409:
        raise BillingError(_detail(response) or "The hosting account cannot change its plan now.")
    if response.status_code != 200:
        logger.warning("plan fit check failed", extra={"status": response.status_code})
        raise BillingError("The hosting account cannot be checked right now; try again.")
    return list(response.json().get("problems") or [])


def _detail(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or "")
    return str(body.get("detail") or "") if isinstance(body, dict) else ""


def preview(subscription: Subscription, plan: Plan) -> Quote:
    """The quote plus the hosting fit check, changing nothing."""
    base = quote(subscription, plan)
    return Quote(**{**base.__dict__, "problems": hosting_fit(subscription, plan)})


def change_plan(subscription_id: str, plan: Plan) -> tuple[Subscription, Quote, Invoice | None]:
    """Switch now (downgrade, credit) or issue the upgrade invoice. See module docstring."""
    subscription = Subscription.objects.select_related("plan").get(pk=subscription_id)
    quote(subscription, plan)  # cheap checks before asking hosting-service
    problems = hosting_fit(subscription, plan)
    if problems:
        raise PlanDoesNotFit(problems)
    return _change(subscription_id, plan)


@transaction.atomic
def _change(subscription_id: str, plan: Plan) -> tuple[Subscription, Quote, Invoice | None]:
    subscription = (
        Subscription.objects.select_for_update().select_related("plan").get(pk=subscription_id)
    )
    now = timezone.now()
    result = quote(subscription, plan, now)
    _void_change_invoices(subscription, now)
    if result.amount > 0:
        invoice = _change_invoice(subscription, plan, result, now)
        subscription.pending_plan = plan
        subscription.save(update_fields=["pending_plan", "updated_at"])
        return subscription, result, invoice
    previous_name = subscription.plan.name
    switch(subscription, plan, now=now)
    if result.amount < 0:
        from . import wallet  # wallet builds on services

        locked = wallet._locked_wallet(str(subscription.user_id))
        wallet._post(
            locked,
            kind=WalletTransaction.Kind.CREDIT,
            amount=-result.amount,
            description=(
                f"{previous_name} → {plan.name}: {result.days_left} kun uchun farq qaytarildi"
            ),
        )
    return subscription, result, None


def _change_invoice(
    subscription: Subscription, plan: Plan, result: Quote, now: datetime
) -> Invoice:
    invoice = Invoice.objects.create(
        number=next_invoice_number(now),
        user_id=subscription.user_id,
        subscription=subscription,
        kind=Invoice.Kind.CHANGE,
        currency=plan.currency,
        total=result.amount,
        issued_at=now,
        due_at=now + timedelta(days=settings.BILLING_INVOICE_DUE_DAYS),
    )
    description = (
        f"{subscription.plan.name} → {plan.name}: {result.days_left} kun uchun farq "
        f"({subscription.current_period_end:%d.%m.%Y} gacha)"
    )
    InvoiceLine.objects.create(
        invoice=invoice,
        description=description[:255],
        quantity=1,
        unit_price=result.amount,
        amount=result.amount,
    )
    publish_event(
        "invoice.created", user_id=str(invoice.user_id), payload=_invoice_payload(invoice)
    )
    return invoice


def _void_change_invoices(subscription: Subscription, now: datetime) -> None:
    subscription.invoices.filter(
        kind=Invoice.Kind.CHANGE, status__in=Invoice.PAYABLE_STATUSES
    ).update(status=Invoice.Status.VOID, updated_at=now)
    if subscription.pending_plan_id:
        subscription.pending_plan = None
        subscription.save(update_fields=["pending_plan", "updated_at"])


def switch(subscription: Subscription, plan: Plan, *, now: datetime) -> None:
    """Put a *locked* subscription on ``plan`` and announce it."""
    previous = subscription.plan
    subscription.plan = plan
    subscription.pending_plan = None
    subscription.save(update_fields=["plan", "pending_plan", "updated_at"])
    subscription.invoices.filter(
        kind=Invoice.Kind.RENEWAL, status__in=Invoice.PAYABLE_STATUSES
    ).update(status=Invoice.Status.VOID, updated_at=now)
    publish_event(
        "subscription.plan_changed",
        user_id=str(subscription.user_id),
        payload={
            "subscription_id": str(subscription.id),
            "plan_code": plan.code,
            "plan_name": plan.name,
            "from_plan": previous.code,
            "service_type": plan.service_type,
            "resource_ref": subscription.resource_ref,
            "current_period_end": subscription.current_period_end.isoformat(),
        },
    )
    logger.info(
        "subscription plan changed",
        extra={"subscription_id": str(subscription.id), "from": previous.code, "to": plan.code},
    )


def apply_paid_change(invoice: Invoice, now: datetime) -> None:
    """A ``change`` invoice was paid: switch to the pending plan (or refund if gone)."""
    subscription = (
        Subscription.objects.select_for_update(of=("self",))
        .select_related("plan", "pending_plan")
        .get(pk=invoice.subscription_id)
    )
    plan = subscription.pending_plan
    if plan is not None and subscription.status == Subscription.Status.ACTIVE:
        switch(subscription, plan, now=now)
        return
    # The subscription ended or the change was withdrawn meanwhile: keep the money safe.
    from . import wallet

    locked = wallet._locked_wallet(str(invoice.user_id))
    wallet._post(
        locked,
        kind=WalletTransaction.Kind.CREDIT,
        amount=invoice.total,
        description=f"Hisob {invoice.number}: tarif almashmadi, mablag' qaytarildi",
        invoice=invoice,
    )
    logger.warning(
        "paid plan change could not be applied; credited",
        extra={"invoice": invoice.number, "subscription_id": str(subscription.id)},
    )


def expire_unpaid_changes(now: datetime | None = None) -> int:
    """Void unpaid upgrade invoices past their due date; the plan stays as it was."""
    now = now or timezone.now()
    expired = 0
    with transaction.atomic():
        stale = Invoice.objects.select_for_update(of=("self",)).filter(
            kind=Invoice.Kind.CHANGE, status=Invoice.Status.OPEN, due_at__lt=now
        )
        for invoice in stale:
            invoice.status = Invoice.Status.VOID
            invoice.save(update_fields=["status", "updated_at"])
            Subscription.objects.filter(pk=invoice.subscription_id).update(
                pending_plan=None, updated_at=now
            )
            expired += 1
    return expired
