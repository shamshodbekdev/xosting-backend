"""Prepaid balance: deposits, approvals and paying invoices from the balance.

Every balance change locks the wallet row, appends an immutable
``WalletTransaction`` and stores the resulting balance, so the ledger always
adds up to ``Wallet.balance``. Lock order is wallet -> invoice everywhere.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.events import publish_event

from . import services
from .models import (
    CardTransfer,
    Deposit,
    DepositSequence,
    HumoAutoPaySettings,
    Invoice,
    InvoiceLine,
    Payment,
    Wallet,
    WalletTransaction,
)

logger = logging.getLogger(__name__)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
RECEIPT_TYPES = {"image/png": PNG_SIGNATURE, "image/jpeg": JPEG_SIGNATURE}


class InsufficientFunds(services.BillingError):
    def __init__(self, shortfall: Decimal) -> None:
        super().__init__(f"Insufficient balance: {shortfall} more is required.")
        self.shortfall = shortfall


class InvalidReceipt(services.BillingError):
    """The uploaded receipt is not an acceptable image."""


# ------------------------------------------------------------------ ledger ---


def get_wallet(user_id: str) -> Wallet:
    wallet, _ = Wallet.objects.get_or_create(
        user_id=user_id, defaults={"currency": settings.BILLING_CURRENCY}
    )
    return wallet


def _locked_wallet(user_id: str) -> Wallet:
    get_wallet(user_id)
    return Wallet.objects.select_for_update().get(user_id=user_id)


def _post(
    wallet: Wallet,
    *,
    kind: str,
    amount: Decimal,
    description: str,
    deposit: Deposit | None = None,
    invoice: Invoice | None = None,
    created_by: str | None = None,
    idempotency_key: str | None = None,
) -> WalletTransaction:
    """Apply ``amount`` (signed) to a *locked* wallet and record the ledger line."""
    new_balance = wallet.balance + amount
    if new_balance < 0:
        raise InsufficientFunds(-new_balance)
    wallet.balance = new_balance
    wallet.save(update_fields=["balance", "updated_at"])
    return WalletTransaction.objects.create(
        user_id=wallet.user_id,
        kind=kind,
        amount=amount,
        balance_after=new_balance,
        currency=wallet.currency,
        description=description,
        deposit=deposit,
        invoice=invoice,
        created_by=created_by,
        idempotency_key=idempotency_key,
    )


# ------------------------------------------------------------- adjustments ---


@dataclass(frozen=True)
class AdjustmentResult:
    entry: WalletTransaction
    created: bool


def adjust_balance(
    user_id: str,
    *,
    amount: Decimal,
    reason: str,
    staff_id: str,
    idempotency_key: str,
    staff_email: str = "",
) -> AdjustmentResult:
    """Staff credit (``amount`` > 0) or debit (< 0) a customer's balance by hand.

    The reason is the ledger line the customer sees. A debit never takes the balance
    below zero. Repeating a request with the same ``idempotency_key`` returns the line
    the first one posted instead of posting again.
    """
    reason = " ".join(reason.split())
    if not reason:
        raise services.BillingError("A reason is required.")
    if amount == 0:
        raise services.BillingError("The amount must not be zero.")
    if abs(amount) > settings.WALLET_MAX_ADJUSTMENT:
        raise services.BillingError(
            f"The amount must not exceed {settings.WALLET_MAX_ADJUSTMENT} in one adjustment."
        )
    key = f"adjust:{staff_id}:{idempotency_key}"[:80]
    if existing := WalletTransaction.objects.filter(idempotency_key=key).first():
        if existing.user_id != uuid.UUID(str(user_id)) or existing.amount != amount:
            raise services.BillingError("This Idempotency-Key was used for another adjustment.")
        return AdjustmentResult(existing, created=False)
    try:
        with transaction.atomic():
            wallet = _locked_wallet(user_id)
            entry = _post(
                wallet,
                kind=WalletTransaction.Kind.ADJUSTMENT,
                amount=amount,
                description=reason[:255],
                created_by=staff_id,
                idempotency_key=key,
            )
            publish_event(
                "wallet.adjusted",
                user_id=str(user_id),
                payload={
                    "transaction_id": str(entry.id),
                    "amount": str(entry.amount),
                    "balance_after": str(entry.balance_after),
                    "currency": entry.currency,
                    "reason": entry.description,
                    "staff_id": staff_id,
                    "staff_email": staff_email,
                },
            )
    except IntegrityError:
        # a concurrent request with the same key won the race
        return AdjustmentResult(WalletTransaction.objects.get(idempotency_key=key), created=False)
    logger.info(
        "balance adjusted",
        extra={"user_id": str(user_id), "amount": str(amount), "staff_id": staff_id},
    )
    return AdjustmentResult(entry, created=True)


# ---------------------------------------------------------------- deposits ---


def _next_deposit_number(now: datetime) -> str:
    sequence, _ = DepositSequence.objects.select_for_update().get_or_create(year=now.year)
    sequence.last_value += 1
    sequence.save(update_fields=["last_value"])
    return f"DEP-{now.year}-{sequence.last_value:06d}"


def _deposit_payload(deposit: Deposit) -> dict:
    return {
        "deposit_id": str(deposit.id),
        "number": deposit.number,
        "amount": str(deposit.amount),
        "currency": deposit.currency,
        "method": deposit.method,
        "channel": deposit.channel,
        "status": deposit.status,
        "reject_reason": deposit.reject_reason,
    }


def _check_amount(amount: Decimal) -> None:
    if amount < settings.WALLET_MIN_DEPOSIT or amount > settings.WALLET_MAX_DEPOSIT:
        raise services.BillingError(
            f"Deposit amount must be between {settings.WALLET_MIN_DEPOSIT} "
            f"and {settings.WALLET_MAX_DEPOSIT}."
        )


def validate_receipt(content: bytes, content_type: str) -> None:
    if not content:
        raise InvalidReceipt("The receipt file is empty.")
    if len(content) > settings.WALLET_RECEIPT_MAX_BYTES:
        limit_mb = settings.WALLET_RECEIPT_MAX_BYTES // (1024 * 1024)
        raise InvalidReceipt(f"The receipt must not exceed {limit_mb} MB.")
    signature = RECEIPT_TYPES.get(content_type)
    # Trust the bytes, not the declared type.
    if signature is None or not content.startswith(signature):
        raise InvalidReceipt("The receipt must be a JPEG or PNG image.")


@transaction.atomic
def create_manual_deposit(
    user_id: str,
    *,
    amount: Decimal,
    method: str,
    receipt: bytes,
    receipt_name: str,
    receipt_content_type: str,
    payer_account: str = "",
    comment: str = "",
) -> Deposit:
    if method not in Deposit.MANUAL_METHODS:
        raise services.BillingError(f"'{method}' is not a manual transfer method.")
    _check_amount(amount)
    validate_receipt(receipt, receipt_content_type)
    deposit = Deposit.objects.create(
        number=_next_deposit_number(timezone.now()),
        user_id=user_id,
        amount=amount,
        currency=settings.BILLING_CURRENCY,
        method=method,
        channel=Deposit.Channel.MANUAL,
        payer_account=payer_account,
        comment=comment,
        receipt=receipt,
        receipt_name=receipt_name[:255],
        receipt_content_type=receipt_content_type,
        receipt_size=len(receipt),
    )
    publish_event("deposit.created", user_id=user_id, payload=_deposit_payload(deposit))
    logger.info("manual deposit submitted", extra={"deposit_id": str(deposit.id)})
    return deposit


@transaction.atomic
def create_online_deposit(user_id: str, *, amount: Decimal, method: str) -> Deposit:
    """Create a pending online deposit and the top-up invoice the provider will pay."""
    if method not in Deposit.ONLINE_METHODS:
        raise services.BillingError(f"'{method}' is not an online payment method.")
    _check_amount(amount)
    now = timezone.now()
    invoice = Invoice.objects.create(
        number=services.next_invoice_number(now),
        user_id=user_id,
        kind=Invoice.Kind.TOPUP,
        currency=settings.BILLING_CURRENCY,
        total=amount,
        issued_at=now,
        due_at=now + timedelta(days=1),
    )
    InvoiceLine.objects.create(
        invoice=invoice,
        description="Account balance top-up",
        quantity=1,
        unit_price=amount,
        amount=amount,
    )
    deposit = Deposit.objects.create(
        number=_next_deposit_number(now),
        user_id=user_id,
        amount=amount,
        currency=settings.BILLING_CURRENCY,
        method=method,
        channel=Deposit.Channel.ONLINE,
        invoice=invoice,
    )
    logger.info("online deposit started", extra={"deposit_id": str(deposit.id)})
    return deposit


@transaction.atomic
def abandon_online_deposit(deposit_id: str) -> None:
    """The checkout could not be opened: void the top-up invoice and close the deposit."""
    deposit = Deposit.objects.select_for_update().get(pk=deposit_id)
    if deposit.status != Deposit.Status.PENDING:
        return
    Invoice.objects.filter(pk=deposit.invoice_id, status=Invoice.Status.OPEN).update(
        status=Invoice.Status.VOID, updated_at=timezone.now()
    )
    deposit.status = Deposit.Status.REJECTED
    deposit.reject_reason = "The payment could not be started."
    deposit.reviewed_at = timezone.now()
    deposit.save(update_fields=["status", "reject_reason", "reviewed_at", "updated_at"])
    publish_event("deposit.failed", user_id=str(deposit.user_id), payload=_deposit_payload(deposit))


def settle_topup(invoice: Invoice, *, now: datetime) -> None:
    """Credit the wallet for a paid top-up invoice (called inside ``record_payment``)."""
    deposit = Deposit.objects.select_for_update().filter(invoice=invoice).first()
    if deposit is None or deposit.status != Deposit.Status.PENDING:
        return
    wallet = _locked_wallet(str(deposit.user_id))
    _post(
        wallet,
        kind=WalletTransaction.Kind.DEPOSIT,
        amount=deposit.amount,
        description=f"Deposit {deposit.number} ({deposit.get_method_display()})",
        deposit=deposit,
    )
    deposit.status = Deposit.Status.APPROVED
    deposit.reviewed_at = now
    deposit.save(update_fields=["status", "reviewed_at", "updated_at"])
    publish_event(
        "deposit.approved", user_id=str(deposit.user_id), payload=_deposit_payload(deposit)
    )


def expired_by_system(deposit: Deposit) -> bool:
    """An auto-confirmed transfer the system closed because no notification matched it
    in time (no person reviewed it). Staff may still approve it: the money can arrive
    late, or with an amount the bot could not match."""
    return (
        deposit.channel == Deposit.Channel.AUTO
        and deposit.status == Deposit.Status.REJECTED
        and deposit.reviewed_by is None
        and deposit.reject_reason == EXPIRED_REASON
    )


def _reviewable(deposit_id: str, *, approving: bool) -> Deposit:
    """A deposit staff may review: pending manual ones, pending auto-confirmed card
    transfers whose notification never matched (e.g. a wrong amount was sent) and, to
    approve only, auto-confirmed transfers that expired without any transfer."""
    deposit = Deposit.objects.select_for_update().get(pk=deposit_id)
    if deposit.channel == Deposit.Channel.ONLINE:
        raise services.BillingError("Online deposits are settled by the payment provider.")
    if deposit.status == Deposit.Status.PENDING:
        return deposit
    if approving and expired_by_system(deposit) and not _has_transfer(deposit):
        return deposit
    raise services.BillingError(f"Deposit is already {deposit.status}.")


def _has_transfer(deposit: Deposit) -> bool:
    return CardTransfer.objects.filter(deposit=deposit).exists()


@transaction.atomic
def approve_deposit(deposit_id: str, *, reviewer_id: str) -> Deposit:
    deposit = Deposit.objects.get(pk=deposit_id)
    wallet = _locked_wallet(str(deposit.user_id))  # wallet first: same order as payments
    deposit = _reviewable(deposit_id, approving=True)
    now = timezone.now()
    _post(
        wallet,
        kind=WalletTransaction.Kind.DEPOSIT,
        amount=deposit.amount,
        description=f"Deposit {deposit.number} ({deposit.get_method_display()})",
        deposit=deposit,
        created_by=reviewer_id,
    )
    deposit.status = Deposit.Status.APPROVED
    deposit.reviewed_by = reviewer_id
    deposit.reviewed_at = now
    deposit.reject_reason = ""
    deposit.save(
        update_fields=["status", "reviewed_by", "reviewed_at", "reject_reason", "updated_at"]
    )
    publish_event(
        "deposit.approved", user_id=str(deposit.user_id), payload=_deposit_payload(deposit)
    )
    logger.info(
        "deposit approved", extra={"deposit_id": str(deposit.id), "reviewer_id": reviewer_id}
    )
    return deposit


@transaction.atomic
def reject_deposit(deposit_id: str, *, reviewer_id: str, reason: str = "") -> Deposit:
    deposit = _reviewable(deposit_id, approving=False)
    deposit.status = Deposit.Status.REJECTED
    deposit.reviewed_by = reviewer_id
    deposit.reviewed_at = timezone.now()
    deposit.reject_reason = reason.strip()[:500]
    deposit.save(
        update_fields=["status", "reviewed_by", "reviewed_at", "reject_reason", "updated_at"]
    )
    publish_event(
        "deposit.rejected", user_id=str(deposit.user_id), payload=_deposit_payload(deposit)
    )
    logger.info(
        "deposit rejected", extra={"deposit_id": str(deposit.id), "reviewer_id": reviewer_id}
    )
    return deposit


# ------------------------------------------------ auto-confirmed card transfers ---
#
# The customer is asked to send a unique amount (requested amount + 1..N so'm) to
# one of our HUMO cards. The bank bot's notification carries only the amount and
# the last four card digits, so (card, amount) identifies the deposit.

# Notification timestamps have minute precision and clocks drift a little.
CLOCK_SKEW = timedelta(minutes=2)
# A transfer that arrives after its deposit expired still settles it automatically
# within this window, as long as exactly one expired deposit fits.
LATE_MATCH_WINDOW = timedelta(hours=24)
EXPIRED_REASON = "The transfer was not received in time."
_ALLOCATION_ATTEMPTS = 5


def card_transfers_configured() -> bool:
    """Receiving cards are set in the environment (``HUMO_CARDS``)."""
    return bool(settings.HUMO_CARDS)


def card_transfers_enabled() -> bool:
    """New HUMO deposits are auto-confirmed: configured and switched on in the admin."""
    return card_transfers_configured() and HumoAutoPaySettings.load().is_enabled


@transaction.atomic
def create_card_transfer_deposit(user_id: str, *, amount: Decimal) -> Deposit:
    """Create a pending HUMO deposit with a unique amount on one of our cards."""
    if not card_transfers_enabled():
        raise services.BillingError("Automatic HUMO confirmation is not configured.")
    _check_amount(amount)
    destination = secrets.choice(settings.HUMO_CARDS)
    suffix_max = settings.HUMO_AMOUNT_SUFFIX_MAX
    taken = set(
        Deposit.objects.filter(
            channel=Deposit.Channel.AUTO,
            status=Deposit.Status.PENDING,
            destination=destination,
            amount__gt=amount,
            amount__lte=amount + suffix_max,
        ).values_list("amount", flat=True)
    )
    free = [amount + s for s in range(1, suffix_max + 1) if amount + s not in taken]
    if not free:
        raise services.BillingError(
            "Too many transfers of this amount are pending; please choose another amount."
        )

    now = timezone.now()
    for _ in range(_ALLOCATION_ATTEMPTS):
        unique_amount = free.pop(secrets.randbelow(len(free)))
        try:
            with transaction.atomic():  # savepoint: a lost race only retries this insert
                deposit = Deposit.objects.create(
                    number=_next_deposit_number(now),
                    user_id=user_id,
                    amount=unique_amount,
                    currency=settings.BILLING_CURRENCY,
                    method=Deposit.Method.HUMO,
                    channel=Deposit.Channel.AUTO,
                    destination=destination,
                    expires_at=now + timedelta(minutes=settings.HUMO_DEPOSIT_TTL_MINUTES),
                )
        except IntegrityError:
            if not free:
                break
            continue
        publish_event("deposit.created", user_id=user_id, payload=_deposit_payload(deposit))
        logger.info("card transfer deposit created", extra={"deposit_id": str(deposit.id)})
        return deposit
    raise services.BillingError("Could not reserve a unique amount; please try again.")


@transaction.atomic
def record_card_transfer(
    *,
    source: str,
    message_id: int,
    amount: Decimal,
    currency: str,
    card_last4: str,
    received_at: datetime,
    performed_at: datetime | None = None,
    raw_text: str = "",
) -> CardTransfer:
    """Store an incoming transfer once and credit the deposit it pays, if any.

    Idempotent per bot message: a notification seen before is returned as is.
    A deposit only matches a transfer that arrived after it was created.
    """
    existing = CardTransfer.objects.filter(source=source, message_id=message_id).first()
    if existing is not None:
        return existing

    candidate = (
        Deposit.objects.filter(
            channel=Deposit.Channel.AUTO,
            status=Deposit.Status.PENDING,
            currency=currency,
            amount=amount,
            destination__endswith=card_last4,
            created_at__lte=received_at + CLOCK_SKEW,
        )
        .order_by("created_at")
        .only("id", "user_id")
        .first()
    )
    if candidate is None:
        candidate = _late_candidate(
            amount=amount, currency=currency, card_last4=card_last4, received_at=received_at
        )
    deposit = None
    if candidate is not None:
        wallet = _locked_wallet(str(candidate.user_id))  # wallet first: same order as approvals
        deposit = Deposit.objects.select_for_update().get(pk=candidate.pk)
        if deposit.status != Deposit.Status.PENDING and not (
            expired_by_system(deposit) and not _has_transfer(deposit)
        ):  # settled concurrently
            deposit = None

    transfer = CardTransfer.objects.create(
        source=source,
        message_id=message_id,
        amount=amount,
        currency=currency,
        card_last4=card_last4,
        performed_at=performed_at,
        received_at=received_at,
        status=CardTransfer.Status.MATCHED if deposit else CardTransfer.Status.UNMATCHED,
        deposit=deposit,
        raw_text=raw_text,
    )
    if deposit is None:
        publish_event(
            "card_transfer.unmatched",
            user_id=None,
            payload={
                "transfer_id": str(transfer.id),
                "amount": str(transfer.amount),
                "currency": transfer.currency,
                "card_last4": transfer.card_last4,
                "received_at": transfer.received_at.isoformat(),
            },
        )
        logger.warning(
            "card transfer did not match a deposit",
            extra={"transfer_id": str(transfer.id), "amount": str(amount), "card": card_last4},
        )
        return transfer

    _settle_with_transfer(wallet, deposit, transfer)
    return transfer


def _late_candidate(
    *, amount: Decimal, currency: str, card_last4: str, received_at: datetime
) -> Deposit | None:
    """The one expired deposit a late transfer pays, if exactly one fits (else: staff)."""
    candidates = list(
        Deposit.objects.filter(
            channel=Deposit.Channel.AUTO,
            status=Deposit.Status.REJECTED,
            reviewed_by__isnull=True,
            reject_reason=EXPIRED_REASON,
            currency=currency,
            amount=amount,
            destination__endswith=card_last4,
            created_at__lte=received_at + CLOCK_SKEW,
            created_at__gte=received_at - LATE_MATCH_WINDOW,
            card_transfer__isnull=True,
        ).only("id", "user_id")[:2]
    )
    return candidates[0] if len(candidates) == 1 else None


def _settle_with_transfer(
    wallet: Wallet, deposit: Deposit, transfer: CardTransfer, *, reviewer_id: str | None = None
) -> None:
    """Credit what the transfer brought and mark the deposit approved (locked rows)."""
    now = timezone.now()
    requested = deposit.amount
    deposit.amount = transfer.amount
    _post(
        wallet,
        kind=WalletTransaction.Kind.DEPOSIT,
        amount=transfer.amount,
        description=f"Deposit {deposit.number} ({deposit.get_method_display()})",
        deposit=deposit,
        created_by=reviewer_id,
    )
    if transfer.amount != requested:
        deposit.comment = (
            f"Requested {requested:.0f}, transferred {transfer.amount:.0f}. {deposit.comment}"
        ).strip()[:500]
    deposit.status = Deposit.Status.APPROVED
    deposit.payer_account = f"*{transfer.card_last4}"[:128]
    deposit.reviewed_by = reviewer_id
    deposit.reviewed_at = now
    deposit.reject_reason = ""
    deposit.save(
        update_fields=[
            "amount",
            "comment",
            "status",
            "payer_account",
            "reviewed_by",
            "reviewed_at",
            "reject_reason",
            "updated_at",
        ]
    )
    publish_event(
        "deposit.approved", user_id=str(deposit.user_id), payload=_deposit_payload(deposit)
    )
    logger.info(
        "card transfer confirmed deposit",
        extra={
            "deposit_id": str(deposit.id),
            "transfer_id": str(transfer.id),
            "reviewer_id": reviewer_id,
        },
    )


@transaction.atomic
def assign_card_transfer(transfer_id: str, *, deposit_id: str, reviewer_id: str) -> CardTransfer:
    """Staff: credit an unmatched transfer to the HUMO deposit it pays.

    For transfers the bot could not match on its own: a different amount than asked
    for, or several expired deposits of the same amount. The amount actually
    transferred is what gets credited.
    """
    deposit = Deposit.objects.get(pk=deposit_id)
    wallet = _locked_wallet(str(deposit.user_id))  # wallet -> deposit -> transfer
    deposit = _reviewable(deposit_id, approving=True)
    if deposit.channel != Deposit.Channel.AUTO:
        raise services.BillingError("Only card-transfer (HUMO) deposits can take a transfer.")
    transfer = CardTransfer.objects.select_for_update().get(pk=transfer_id)
    if transfer.status != CardTransfer.Status.UNMATCHED:
        raise services.BillingError("This transfer is already credited.")
    if transfer.currency != deposit.currency:
        raise services.BillingError("The transfer and the deposit use different currencies.")
    if not deposit.destination.endswith(transfer.card_last4):
        raise services.BillingError("The transfer went to a different card.")
    if deposit.created_at > transfer.received_at + CLOCK_SKEW:
        raise services.BillingError("The transfer arrived before this deposit was opened.")
    transfer.status = CardTransfer.Status.MATCHED
    transfer.deposit = deposit
    transfer.save(update_fields=["status", "deposit"])
    _settle_with_transfer(wallet, deposit, transfer, reviewer_id=reviewer_id)
    return transfer


def expire_card_transfer_deposits(now: datetime | None = None) -> int:
    """Close auto-confirmed deposits whose transfer never arrived (after a grace period)."""
    now = now or timezone.now()
    cutoff = now - timedelta(minutes=settings.HUMO_MATCH_GRACE_MINUTES)
    with transaction.atomic():
        stale = list(
            Deposit.objects.select_for_update().filter(
                channel=Deposit.Channel.AUTO, status=Deposit.Status.PENDING, expires_at__lt=cutoff
            )
        )
        for deposit in stale:
            deposit.status = Deposit.Status.REJECTED
            deposit.reject_reason = EXPIRED_REASON
            deposit.reviewed_at = now
            deposit.save(update_fields=["status", "reject_reason", "reviewed_at", "updated_at"])
            publish_event(
                "deposit.expired", user_id=str(deposit.user_id), payload=_deposit_payload(deposit)
            )
    expired = len(stale)
    if expired:
        logger.info("card transfer deposits expired", extra={"count": expired})
    return expired


# ---------------------------------------------------------------- payments ---


@transaction.atomic
def pay_invoice_with_balance(invoice_id: str, *, user_id: str) -> services.PaymentResult:
    """Pay one of the user's invoices from their balance. Idempotent per invoice."""
    wallet = _locked_wallet(user_id)
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id, user_id=user_id)
    if invoice.kind == Invoice.Kind.TOPUP:
        raise services.BillingError("A top-up invoice cannot be paid from the balance.")
    if invoice.status not in Invoice.PAYABLE_STATUSES:
        raise services.BillingError(f"Invoice is {invoice.status} and cannot be paid.")
    if invoice.currency != wallet.currency:
        raise services.BillingError("Invoice currency differs from the balance currency.")
    if wallet.balance < invoice.total:
        raise InsufficientFunds(invoice.total - wallet.balance)

    _post(
        wallet,
        kind=WalletTransaction.Kind.PAYMENT,
        amount=-invoice.total,
        description=f"Invoice {invoice.number}",
        invoice=invoice,
        created_by=user_id,
    )
    return services.record_payment(
        str(invoice.pk),
        amount=invoice.total,
        provider=Payment.Provider.BALANCE,
        idempotency_key=f"balance:{invoice.pk}",
        recorded_by=user_id,
    )
