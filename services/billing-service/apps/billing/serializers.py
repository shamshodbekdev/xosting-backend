from decimal import Decimal

from django.conf import settings
from django.utils.text import slugify
from rest_framework import serializers

from . import wallet
from .models import (
    CardTransfer,
    Deposit,
    Invoice,
    InvoiceLine,
    Payment,
    Plan,
    ServiceType,
    Subscription,
    Wallet,
    WalletTransaction,
)
from .plan_change import HOSTING_LIMIT_FEATURES, hosting_plan_exists

BILLING_CYCLES = {"monthly": 1, "yearly": 12}


class PlanSerializer(serializers.ModelSerializer):
    billing_periods = serializers.ListField(child=serializers.IntegerField(), read_only=True)

    class Meta:
        model = Plan
        fields = [
            "code",
            "name",
            "service_type",
            "description",
            "price",
            "annual_price",
            "currency",
            "period_months",
            "billing_periods",
            "features",
            "is_popular",
        ]


class ManagedPlanSerializer(serializers.ModelSerializer):
    """Staff view of a plan, including hidden ones."""

    code = serializers.SlugField(max_length=64, required=False)
    billing_periods = serializers.ListField(child=serializers.IntegerField(), read_only=True)

    class Meta:
        model = Plan
        fields = [
            "code",
            "name",
            "service_type",
            "description",
            "price",
            "annual_price",
            "currency",
            "period_months",
            "billing_periods",
            "features",
            "is_active",
            "is_popular",
            "sort_order",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate_features(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Features must be a JSON object.")
        return value

    def validate(self, attrs: dict) -> dict:
        self._check_hosting(attrs)
        if self.instance is None and not attrs.get("code"):
            base = slugify(f"{attrs.get('service_type', 'plan')}-{attrs.get('name', '')}")[:56]
            code, suffix = base or "plan", 2
            while Plan.objects.filter(code=code).exists():
                code = f"{base}-{suffix}"
                suffix += 1
            attrs["code"] = code
        elif (
            self.instance is not None
            and attrs.get("code", self.instance.code) != self.instance.code
        ):
            raise serializers.ValidationError({"code": "The plan code cannot be changed."})
        return attrs

    def _check_hosting(self, attrs: dict) -> None:
        """Hosting limits come from the panel; a plan on sale must be one it can provision."""
        instance = self.instance
        service_type = attrs.get("service_type", instance.service_type if instance else "")
        if service_type != ServiceType.HOSTING:
            return
        if instance is not None and "features" in attrs:
            before, after = instance.features or {}, attrs["features"] or {}
            changed = [k for k in HOSTING_LIMIT_FEATURES if before.get(k) != after.get(k)]
            if changed:
                raise serializers.ValidationError(
                    {
                        "features": "Hosting limits ("
                        + ", ".join(changed)
                        + ") come from the control panel preset and cannot be changed here."
                    }
                )
        goes_on_sale = attrs.get("is_active", instance.is_active if instance else True)
        was_on_sale = instance is not None and instance.is_active
        if goes_on_sale and not was_on_sale:
            code = attrs.get("code") or (instance.code if instance else "")
            if not code or not hosting_plan_exists(code):
                raise serializers.ValidationError(
                    {
                        "is_active": "The control panel has no preset for this plan, so it cannot "
                        "be sold yet. Create the preset first, or save the plan hidden."
                    }
                )


class SubscriptionSerializer(serializers.ModelSerializer):
    plan = PlanSerializer(read_only=True)
    amount = serializers.SerializerMethodField(help_text="Price of one billing period.")
    open_invoice = serializers.SerializerMethodField(help_text="Latest unpaid invoice, if any.")
    pending_plan = serializers.SlugRelatedField(
        slug_field="code",
        read_only=True,
        help_text="Plan an unpaid upgrade (change invoice) will switch to.",
    )

    class Meta:
        model = Subscription
        fields = [
            "id",
            "user_id",
            "plan",
            "status",
            "period_months",
            "amount",
            "auto_renew",
            "current_period_start",
            "current_period_end",
            "cancelled_at",
            "resource_ref",
            "is_trial",
            "pending_plan",
            "open_invoice",
            "created_at",
        ]
        read_only_fields = fields

    def get_amount(self, obj: Subscription) -> str | None:
        try:
            return str(obj.plan.price_for(obj.period_months, obj.resource_ref))
        except ValueError:
            return None

    def get_open_invoice(self, obj: Subscription) -> str | None:
        invoices = [
            i for i in obj.invoices.all() if i.status in Invoice.PAYABLE_STATUSES
        ]  # prefetched
        return str(invoices[0].pk) if invoices else None


class SubscribeSerializer(serializers.Serializer):
    plan_code = serializers.SlugField()
    billing_cycle = serializers.ChoiceField(choices=sorted(BILLING_CYCLES), required=False)
    resource_ref = serializers.CharField(
        max_length=128,
        required=False,
        default="",
        help_text="What the subscription is for, e.g. the domain of a hosting plan.",
    )

    def validate_plan_code(self, value: str) -> Plan:
        try:
            return Plan.objects.get(code=value, is_active=True)
        except Plan.DoesNotExist as exc:
            raise serializers.ValidationError("Unknown or inactive plan.") from exc

    def validate_resource_ref(self, value: str) -> str:
        return value.strip().lower()


class InvoiceLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceLine
        fields = ["description", "quantity", "unit_price", "amount"]


class InvoiceSerializer(serializers.ModelSerializer):
    lines = InvoiceLineSerializer(many=True, read_only=True)
    plan_code = serializers.SerializerMethodField()
    plan_name = serializers.SerializerMethodField()
    service_type = serializers.SerializerMethodField()
    period_months = serializers.SerializerMethodField()
    resource_ref = serializers.SerializerMethodField()
    payment_provider = serializers.SerializerMethodField(
        help_text="How the invoice was paid (succeeded payment)."
    )

    class Meta:
        model = Invoice
        fields = [
            "id",
            "number",
            "user_id",
            "subscription",
            "kind",
            "status",
            "currency",
            "total",
            "period_start",
            "period_end",
            "issued_at",
            "due_at",
            "paid_at",
            "lines",
            "plan_code",
            "plan_name",
            "service_type",
            "period_months",
            "resource_ref",
            "payment_provider",
        ]
        read_only_fields = fields

    @staticmethod
    def _subscription(obj: Invoice) -> Subscription | None:
        return obj.subscription if obj.subscription_id else None

    def get_plan_code(self, obj: Invoice) -> str | None:
        sub = self._subscription(obj)
        return sub.plan.code if sub else None

    def get_plan_name(self, obj: Invoice) -> str | None:
        sub = self._subscription(obj)
        return sub.plan.name if sub else None

    def get_service_type(self, obj: Invoice) -> str | None:
        sub = self._subscription(obj)
        return sub.plan.service_type if sub else None

    def get_period_months(self, obj: Invoice) -> int | None:
        sub = self._subscription(obj)
        return sub.period_months if sub else None

    def get_resource_ref(self, obj: Invoice) -> str:
        sub = self._subscription(obj)
        return sub.resource_ref if sub else ""

    def get_payment_provider(self, obj: Invoice) -> str | None:
        succeeded = [p for p in obj.payments.all() if p.status == Payment.Status.SUCCEEDED]
        return succeeded[0].provider if succeeded else None


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = [
            "id",
            "invoice",
            "amount",
            "currency",
            "provider",
            "provider_transaction_id",
            "status",
            "created_at",
        ]
        read_only_fields = fields


class RecordPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    # Balance payments go through ``pay-with-balance`` so the wallet is debited.
    provider = serializers.ChoiceField(
        choices=[c for c in Payment.Provider.choices if c[0] != Payment.Provider.BALANCE]
    )
    provider_transaction_id = serializers.CharField(max_length=128, required=False, default="")


# ------------------------------------------------------------------ wallet ---


class WalletSerializer(serializers.ModelSerializer):
    class Meta:
        model = Wallet
        fields = ["user_id", "balance", "currency", "updated_at"]
        read_only_fields = fields


class WalletTransactionSerializer(serializers.ModelSerializer):
    deposit_number = serializers.CharField(source="deposit.number", default=None, read_only=True)
    deposit_method = serializers.CharField(source="deposit.method", default=None, read_only=True)
    invoice_number = serializers.CharField(source="invoice.number", default=None, read_only=True)

    class Meta:
        model = WalletTransaction
        fields = [
            "id",
            "kind",
            "amount",
            "balance_after",
            "currency",
            "description",
            "deposit",
            "deposit_number",
            "deposit_method",
            "invoice",
            "invoice_number",
            "created_at",
        ]
        read_only_fields = fields


class DepositSerializer(serializers.ModelSerializer):
    has_receipt = serializers.BooleanField(read_only=True)
    #: Staff can approve it now (pending, or an auto transfer that expired unpaid).
    can_approve = serializers.SerializerMethodField()
    #: Staff can reject it now (pending, not an online payment).
    can_reject = serializers.SerializerMethodField()

    class Meta:
        model = Deposit
        fields = [
            "id",
            "number",
            "user_id",
            "amount",
            "currency",
            "method",
            "channel",
            "status",
            "payer_account",
            "comment",
            "has_receipt",
            "receipt_content_type",
            "invoice",
            "destination",
            "expires_at",
            "reviewed_by",
            "reviewed_at",
            "reject_reason",
            "can_approve",
            "can_reject",
            "created_at",
        ]
        read_only_fields = fields

    def get_can_reject(self, deposit: Deposit) -> bool:
        return (
            deposit.channel != Deposit.Channel.ONLINE and deposit.status == Deposit.Status.PENDING
        )

    def get_can_approve(self, deposit: Deposit) -> bool:
        if self.get_can_reject(deposit):
            return True
        if not wallet.expired_by_system(deposit):
            return False
        try:
            deposit.card_transfer  # noqa: B018  (reverse one-to-one: raises when absent)
        except CardTransfer.DoesNotExist:
            return True
        return False


class CardTransferSerializer(serializers.ModelSerializer):
    deposit_number = serializers.CharField(source="deposit.number", default=None)

    class Meta:
        model = CardTransfer
        fields = [
            "id",
            "source",
            "amount",
            "currency",
            "card_last4",
            "performed_at",
            "received_at",
            "status",
            "deposit",
            "deposit_number",
            "raw_text",
        ]
        read_only_fields = fields


class CardTransferAssignSerializer(serializers.Serializer):
    deposit = serializers.UUIDField()


def is_card_transfer(attrs: dict) -> bool:
    """A HUMO deposit without a receipt is confirmed automatically, when configured."""
    return (
        attrs["method"] == Deposit.Method.HUMO
        and attrs.get("receipt") is None
        and wallet.card_transfers_enabled()
    )


class DepositCreateSerializer(serializers.Serializer):
    """Online methods need only an amount; manual transfers need a receipt image.

    HUMO deposits without a receipt are auto-confirmed card transfers when
    HUMO Auto Pay is configured and enabled: the response then carries the exact amount and
    card to pay to.
    """

    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    method = serializers.ChoiceField(choices=Deposit.Method.choices)
    receipt = serializers.FileField(required=False)
    payer_account = serializers.CharField(max_length=128, required=False, default="")
    comment = serializers.CharField(max_length=500, required=False, default="", allow_blank=True)

    def validate(self, attrs: dict) -> dict:
        from . import methods

        option = methods.option_for(attrs["method"])
        if option is None:
            raise serializers.ValidationError(
                {"method": "This payment method is not available."}, code="method_unavailable"
            )
        if not option.min_amount <= attrs["amount"] <= option.max_amount:
            raise serializers.ValidationError(
                {
                    "amount": f"The amount must be between {option.min_amount:.0f} "
                    f"and {option.max_amount:.0f}."
                },
                code="amount_out_of_range",
            )
        if attrs["method"] in Deposit.MANUAL_METHODS and not is_card_transfer(attrs):
            receipt = attrs.get("receipt")
            if receipt is None:
                raise serializers.ValidationError({"receipt": "A payment receipt is required."})
            if receipt.size > settings.WALLET_RECEIPT_MAX_BYTES:
                limit_mb = settings.WALLET_RECEIPT_MAX_BYTES // (1024 * 1024)
                raise serializers.ValidationError(
                    {"receipt": f"The receipt must not exceed {limit_mb} MB."}
                )
        return attrs


class DepositMethodOptionSerializer(serializers.Serializer):
    method = serializers.CharField()
    kind = serializers.ChoiceField(choices=["online", "transfer"])
    auto_confirm = serializers.BooleanField()
    min_amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    max_amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class ReceivingCardSerializer(serializers.Serializer):
    number = serializers.CharField()
    holder = serializers.CharField(allow_blank=True)


class DepositOptionsSerializer(serializers.Serializer):
    currency = serializers.CharField()
    min_amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    max_amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    humo_auto_confirm = serializers.BooleanField()
    methods = DepositMethodOptionSerializer(many=True)
    #: The HUMO card to transfer to when HUMO deposits need a receipt (no auto-confirm).
    humo_card = ReceivingCardSerializer(allow_null=True)


class WalletAdjustSerializer(serializers.Serializer):
    """Staff: credit or debit a customer's balance by hand."""

    direction = serializers.ChoiceField(choices=["credit", "debit"])
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("1"))
    reason = serializers.CharField(min_length=3, max_length=255, trim_whitespace=True)

    def signed_amount(self) -> Decimal:
        amount = self.validated_data["amount"]
        return amount if self.validated_data["direction"] == "credit" else -amount


class WalletAdjustmentSerializer(serializers.Serializer):
    transaction = WalletTransactionSerializer(source="entry")
    wallet = WalletSerializer()


class DepositRejectSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=500, required=False, default="", allow_blank=True)


class CheckoutSessionSerializer(serializers.Serializer):
    provider = serializers.CharField()
    account = serializers.CharField()
    payment_url = serializers.URLField(allow_null=True)


class CardTransferInstructionsSerializer(serializers.Serializer):
    """What the customer must send for an auto-confirmed card transfer."""

    card_number = serializers.CharField()
    card_holder = serializers.CharField(allow_blank=True)
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    currency = serializers.CharField()
    expires_at = serializers.DateTimeField()


class DepositCreatedSerializer(serializers.Serializer):
    deposit = DepositSerializer()
    checkout = CheckoutSessionSerializer(allow_null=True)
    transfer = CardTransferInstructionsSerializer(allow_null=True)
