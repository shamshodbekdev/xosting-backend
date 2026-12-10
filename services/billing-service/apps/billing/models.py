import uuid
from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


DOMAIN_PRICES_KEY = "xosting:domain-prices"  # published by domain-service (app.pricing)
DOMAIN_PLAN_OPS = {"domain-transfer": "transfer", "domain-renewal": "renew"}


def _published_domain_prices() -> dict | None:
    """The price list domain-service publishes after every change, or None."""
    import json

    from apps.core import events

    try:
        raw = events.get_redis().get(DOMAIN_PRICES_KEY)
    except Exception:  # noqa: BLE001 - Redis down: fall back to the static list
        return None
    if not raw:
        return None
    try:
        tlds = json.loads(raw).get("tlds")
    except ValueError:
        return None
    return tlds or None


def domain_price(name: str, op: str = "register") -> Decimal:
    """Yearly price of ``name`` for ``op`` (register | renew | transfer), in UZS.

    Uses the list domain-service publishes (registrar cost x rate x markup, or the price
    staff typed); before the first sync, ``DOMAIN_TLD_PRICES``. ValueError when ``name``
    cannot be sold.
    """
    from django.conf import settings

    name = name.strip().lower().rstrip(".")
    published = _published_domain_prices()
    zones = (
        published
        if published is not None
        else {
            tld: {"register": str(p), "renew": str(p), "transfer": str(p)}
            for tld, p in settings.DOMAIN_TLD_PRICES.items()
        }
    )
    labels = name.split(".")
    zone = next(
        (".".join(labels[i:]) for i in range(1, len(labels)) if ".".join(labels[i:]) in zones),
        None,
    )
    if zone is None:
        raise ValueError(f".{labels[-1]} domains are not sold.")
    if "." in name[: -len(zone) - 1]:
        raise ValueError("Only a second-level name can be registered (example.com).")
    entry = zones[zone]
    value = entry.get(op) or (entry.get("register") if op == "renew" else None)
    if not value:
        raise ValueError(f".{zone} domains cannot be transferred.")
    return Decimal(str(value))


class ServiceType(models.TextChoices):
    HOSTING = "hosting", "Shared hosting"
    VPS = "vps", "VPS"
    DOMAIN = "domain", "Domain"
    SSL = "ssl", "SSL certificate"


class Plan(TimestampedModel):
    class Period(models.IntegerChoices):
        MONTHLY = 1, "Monthly"
        QUARTERLY = 3, "Quarterly"
        SEMIANNUAL = 6, "Semi-annual"
        ANNUAL = 12, "Annual"

    code = models.SlugField(max_length=64, unique=True)
    name = models.CharField(max_length=120)
    service_type = models.CharField(max_length=16, choices=ServiceType.choices)
    description = models.TextField(blank=True)
    price = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0"))]
    )
    currency = models.CharField(max_length=3, default="UZS")
    period_months = models.PositiveSmallIntegerField(choices=Period.choices, default=Period.MONTHLY)
    annual_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Total price for 12 months when billed yearly (enables the yearly cycle).",
    )
    features = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    is_popular = models.BooleanField(default=False, help_text="Highlighted in the catalogue.")
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["service_type", "sort_order", "price"]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"

    @property
    def billing_periods(self) -> list[int]:
        """Billing periods (months) a customer can choose for this plan."""
        periods = [self.period_months]
        if self.annual_price is not None and self.period_months != 12:
            periods.append(12)
        return periods

    def price_for(
        self, period_months: int, resource_ref: str = "", op: str | None = None
    ) -> Decimal:
        """Price of one billing period. A domain is priced by its zone (yearly): ``op`` is
        register, renew or transfer (by default what this plan does)."""
        if self.service_type == ServiceType.DOMAIN and resource_ref:
            op = op or DOMAIN_PLAN_OPS.get(self.code, "register")
            return (domain_price(resource_ref, op) * period_months / 12).quantize(Decimal("0.01"))
        return self._plan_price(period_months)

    def _plan_price(self, period_months: int) -> Decimal:
        if period_months == self.period_months:
            return self.price
        if period_months == 12 and self.annual_price is not None:
            return self.annual_price
        raise ValueError(f"Plan {self.code} cannot be billed every {period_months} month(s).")


class Subscription(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending payment"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user_id = models.UUIDField(db_index=True)
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    period_months = models.PositiveSmallIntegerField(
        default=1, help_text="Billing period chosen at order time."
    )
    auto_renew = models.BooleanField(default=True)
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    # upgrade waiting for its "change" invoice to be paid (see plan_change.py)
    pending_plan = models.ForeignKey(
        Plan, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    resource_ref = models.CharField(
        max_length=128, blank=True, help_text="Identifier of the provisioned resource."
    )
    # Free trial granted by staff (services.grant_trial): no invoice for the trial period;
    # when it ends the service is suspended at once and a first invoice is issued.
    is_trial = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "current_period_end"])]

    def __str__(self) -> str:
        return f"{self.plan.code} for {self.user_id} [{self.status}]"


class InvoiceSequence(models.Model):
    """Gap-free, per-year invoice numbering (row-locked during allocation)."""

    year = models.PositiveSmallIntegerField(primary_key=True)
    last_value = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"{self.year}: {self.last_value}"


class Invoice(TimestampedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        OVERDUE = "overdue", "Overdue"
        PAID = "paid", "Paid"
        VOID = "void", "Void"

    class Kind(models.TextChoices):
        NEW = "new", "New subscription"
        RENEWAL = "renewal", "Renewal"
        TOPUP = "topup", "Balance top-up"
        CHANGE = "change", "Plan change"

    PAYABLE_STATUSES = (Status.OPEN, Status.OVERDUE)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=32, unique=True)
    user_id = models.UUIDField(db_index=True)
    subscription = models.ForeignKey(
        Subscription, on_delete=models.PROTECT, related_name="invoices", null=True, blank=True
    )
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.NEW)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    currency = models.CharField(max_length=3)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    issued_at = models.DateTimeField()
    due_at = models.DateTimeField()
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-issued_at"]
        indexes = [models.Index(fields=["status", "due_at"])]
        constraints = [
            # At most one renewal invoice per subscription billing period.
            models.UniqueConstraint(
                fields=["subscription", "period_start"],
                condition=Q(kind="renewal") & ~Q(status="void"),
                name="uniq_renewal_invoice_per_period",
            ),
        ]

    def __str__(self) -> str:
        return self.number


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=255)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    def __str__(self) -> str:
        return self.description


class Payment(models.Model):
    class Provider(models.TextChoices):
        MANUAL = "manual", "Manual (staff)"
        PAYME = "payme", "Payme"
        CLICK = "click", "Click"
        UZUM = "uzum", "Uzum"
        CHECKOUT = "checkout", "CHECKOUT.UZ"
        PAYNET = "paynet", "Paynet"
        BALANCE = "balance", "Account balance"

    class Status(models.TextChoices):
        SUCCEEDED = "succeeded", "Succeeded"
        REFUNDED = "refunded", "Refunded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="payments")
    user_id = models.UUIDField(db_index=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    provider = models.CharField(max_length=16, choices=Provider.choices)
    provider_transaction_id = models.CharField(max_length=128, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUCCEEDED)
    idempotency_key = models.CharField(max_length=128, unique=True)
    recorded_by = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "provider_transaction_id"],
                condition=~Q(provider_transaction_id=""),
                name="uniq_provider_transaction",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.amount} {self.currency} via {self.provider}"


# ----------------------------------------------------------------- wallet ---


class Wallet(models.Model):
    """Prepaid account balance of one customer. Changed only through ``wallet.py``."""

    user_id = models.UUIDField(primary_key=True)
    balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0"))
    currency = models.CharField(max_length=3, default="UZS")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(balance__gte=0), name="wallet_balance_non_negative"),
        ]

    def __str__(self) -> str:
        return f"{self.user_id}: {self.balance} {self.currency}"


class DepositSequence(models.Model):
    """Gap-free, per-year deposit numbering (row-locked during allocation)."""

    year = models.PositiveSmallIntegerField(primary_key=True)
    last_value = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"{self.year}: {self.last_value}"


class Deposit(TimestampedModel):
    """A request to add money to the wallet.

    * ``online``: paid through a payment provider; settled automatically when
      its top-up invoice is paid.
    * ``manual``: card / crypto transfer with an uploaded receipt; staff
      approve or reject it.
    """

    class Method(models.TextChoices):
        PAYME = "payme", "Payme"
        CLICK = "click", "Click"
        UZUM = "uzum", "Uzum"
        PAYNET = "paynet", "Paynet"
        CHECKOUT = "checkout", "CHECKOUT.UZ"
        HUMO = "humo", "Humo card"
        UZCARD = "uzcard", "Uzcard"
        VISA = "visa", "Visa card"
        TON = "ton", "TON wallet"

    ONLINE_METHODS = (Method.CHECKOUT, Method.PAYME, Method.CLICK, Method.UZUM, Method.PAYNET)
    MANUAL_METHODS = (Method.HUMO, Method.UZCARD, Method.VISA, Method.TON)

    class Channel(models.TextChoices):
        ONLINE = "online", "Online payment"
        MANUAL = "manual", "Manual transfer"
        AUTO = "auto", "Card transfer (auto-confirmed)"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=32, unique=True)
    user_id = models.UUIDField(db_index=True)
    amount = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    currency = models.CharField(max_length=3, default="UZS")
    method = models.CharField(max_length=16, choices=Method.choices)
    channel = models.CharField(max_length=16, choices=Channel.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    payer_account = models.CharField(
        max_length=128, blank=True, help_text="Card number (masked) or wallet the money came from."
    )
    comment = models.CharField(max_length=500, blank=True)
    # Receipts are small images (<= 5 MB). Keeping them in the database keeps the
    # service stateless: no shared volume across replicas, read-only root FS.
    receipt = models.BinaryField(null=True, blank=True, editable=False)
    receipt_name = models.CharField(max_length=255, blank=True)
    receipt_content_type = models.CharField(max_length=64, blank=True)
    receipt_size = models.PositiveIntegerField(default=0)
    invoice = models.OneToOneField(
        Invoice,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="deposit",
        help_text="Top-up invoice paid through the payment provider (online deposits).",
    )
    # Auto-confirmed card transfers: the card the customer pays to and the moment
    # the exact-amount offer runs out.
    destination = models.CharField(
        max_length=32, blank=True, help_text="Receiving card number (auto-confirmed transfers)."
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.UUIDField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "channel", "created_at"])]
        constraints = [
            # The amount is what identifies an incoming transfer, so it must be
            # unique among the pending auto-confirmed deposits on one card.
            models.UniqueConstraint(
                fields=["destination", "amount"],
                condition=Q(channel="auto", status="pending"),
                name="uniq_pending_auto_deposit_amount",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.number} {self.amount} {self.currency} [{self.status}]"

    @property
    def has_receipt(self) -> bool:
        return self.receipt_size > 0


class WalletTransaction(models.Model):
    """Immutable ledger line. The wallet balance equals the sum of its lines."""

    class Kind(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        PAYMENT = "payment", "Invoice payment"
        ADJUSTMENT = "adjustment", "Manual adjustment"
        CREDIT = "credit", "Plan change credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user_id = models.UUIDField(db_index=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    amount = models.DecimalField(
        max_digits=14, decimal_places=2, help_text="Positive for credits, negative for debits."
    )
    balance_after = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3, default="UZS")
    description = models.CharField(max_length=255, blank=True)
    deposit = models.OneToOneField(
        Deposit, on_delete=models.PROTECT, null=True, blank=True, related_name="ledger_entry"
    )
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="ledger_entries"
    )
    created_by = models.UUIDField(null=True, blank=True)
    # Manual adjustments: the client's Idempotency-Key, so a retried request posts once
    idempotency_key = models.CharField(max_length=80, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # An invoice is paid from the balance at most once.
            models.UniqueConstraint(
                fields=["invoice"],
                condition=Q(kind="payment"),
                name="uniq_wallet_payment_per_invoice",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.amount} {self.currency}"


class CardTransfer(models.Model):
    """An incoming card transfer reported by the bank's notification bot.

    Every credit notification is stored exactly once (keyed by the bot message),
    which makes processing idempotent and leaves an audit trail of transfers that
    could not be matched to a deposit.
    """

    class Source(models.TextChoices):
        HUMO = "humo", "HUMO (@HUMOcardbot)"

    class Status(models.TextChoices):
        MATCHED = "matched", "Matched to a deposit"
        UNMATCHED = "unmatched", "No matching deposit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.CharField(max_length=16, choices=Source.choices)
    message_id = models.BigIntegerField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    card_last4 = models.CharField(max_length=4)
    performed_at = models.DateTimeField(
        null=True, blank=True, help_text="Time printed in the notification."
    )
    received_at = models.DateTimeField(help_text="When the notification reached us.")
    status = models.CharField(max_length=16, choices=Status.choices)
    deposit = models.OneToOneField(
        Deposit, on_delete=models.PROTECT, null=True, blank=True, related_name="card_transfer"
    )
    raw_text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["source", "message_id"], name="uniq_card_transfer_message"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source} *{self.card_last4} {self.amount} {self.currency} [{self.status}]"


class HumoAutoPaySettings(models.Model):
    """Admin switch for HUMO auto-confirmation (a single row, ``pk=1``).

    Auto-confirmation also needs ``HUMO_CARDS`` (and, for the listener, Telegram
    credentials) in the environment. Switching it off stops new auto-confirmed
    deposits: customers are asked for a receipt instead. Deposits already
    waiting for a transfer are still credited when their transfer arrives,
    because the customer may already have sent the money.
    """

    SINGLETON_ID = 1

    is_enabled = models.BooleanField(
        default=True,
        verbose_name="HUMO Auto Pay enabled",
        help_text="Offer HUMO transfers with automatic confirmation via @HUMOcardbot.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "HUMO Auto Pay settings"
        verbose_name_plural = "HUMO Auto Pay settings"

    def __str__(self) -> str:
        return "HUMO Auto Pay"

    def save(self, *args, **kwargs) -> None:
        self.pk = self.SINGLETON_ID
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "HumoAutoPaySettings":
        obj, _ = cls.objects.get_or_create(pk=cls.SINGLETON_ID)
        return obj
