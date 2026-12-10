import logging

from django.conf import settings
from django.db.models import QuerySet
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import generics, mixins, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.notices import customers
from apps.payments import services as payments
from apps.payments.providers.base import ProviderError, ProviderMisconfigured

from . import methods, plan_change, services, wallet
from .models import (
    CardTransfer,
    Deposit,
    Invoice,
    Plan,
    Subscription,
    Wallet,
    WalletTransaction,
)
from .permissions import IsStaff
from .serializers import (
    BILLING_CYCLES,
    CardTransferAssignSerializer,
    CardTransferSerializer,
    DepositCreatedSerializer,
    DepositCreateSerializer,
    DepositOptionsSerializer,
    DepositRejectSerializer,
    DepositSerializer,
    InvoiceSerializer,
    ManagedPlanSerializer,
    PaymentSerializer,
    PlanSerializer,
    RecordPaymentSerializer,
    SubscribeSerializer,
    SubscriptionSerializer,
    WalletAdjustmentSerializer,
    WalletAdjustSerializer,
    WalletSerializer,
    WalletTransactionSerializer,
    is_card_transfer,
)

logger = logging.getLogger(__name__)


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"
    default_detail = "The request conflicts with the current state of the resource."


class PlanDoesNotFitError(Conflict):
    default_code = "plan_does_not_fit"
    default_detail = "The hosting account uses more than the new plan allows."


class InsufficientFundsError(Conflict):
    default_code = "insufficient_funds"
    default_detail = "Insufficient balance."


class ProviderUnavailableError(Conflict):
    default_code = "provider_unavailable"
    default_detail = "This payment method is currently unavailable."


class BadGateway(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_code = "provider_error"
    default_detail = "The payment provider could not process the request."


class OwnedQuerysetMixin:
    """Customers see only their own records. Staff reach any record by id (approve, refund,
    receipt...), but a *list* shows their own records unless they ask for others: a staff
    member opening my.xosting.net is a customer there. ``?user_id=`` lists one customer,
    ``?scope=all`` everyone (the admin panel)."""

    def scope_queryset(self, queryset: QuerySet) -> QuerySet:
        user = self.request.user
        params = self.request.query_params
        if user.is_staff:
            if user_id := params.get("user_id"):
                return queryset.filter(user_id=user_id)
            if params.get("scope") == "all" or getattr(self, "action", None) != "list":
                return queryset
        return queryset.filter(user_id=user.id)


class PlanViewSet(viewsets.ReadOnlyModelViewSet):
    """Public product catalogue."""

    serializer_class = PlanSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []
    lookup_field = "code"
    pagination_class = None

    @extend_schema(parameters=[OpenApiParameter("service_type", str)])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self) -> QuerySet:
        queryset = Plan.objects.filter(is_active=True)
        service_type = self.request.query_params.get("service_type")
        return queryset.filter(service_type=service_type) if service_type else queryset


class SubscriptionViewSet(
    OwnedQuerysetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = SubscriptionSerializer

    def get_queryset(self) -> QuerySet:
        queryset = self.scope_queryset(
            Subscription.objects.select_related("plan").prefetch_related("invoices")
        )
        if status_filter := self.request.query_params.get("status"):
            queryset = queryset.filter(status=status_filter)
        if service_type := self.request.query_params.get("service_type"):
            queryset = queryset.filter(plan__service_type=service_type)
        return queryset

    @extend_schema(request=SubscribeSerializer, responses={201: SubscriptionSerializer})
    def create(self, request) -> Response:
        serializer = SubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cycle = data.get("billing_cycle")
        try:
            subscription, invoice = services.subscribe(
                str(request.user.id),
                data["plan_code"],
                period_months=BILLING_CYCLES[cycle] if cycle else None,
                resource_ref=data["resource_ref"],
            )
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(
            {
                "subscription": SubscriptionSerializer(subscription).data,
                "invoice": InvoiceSerializer(invoice).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        request=SubscribeSerializer,
        responses=OpenApiResponse(description="GET: eligible, hours, reason. POST: subscription"),
    )
    @action(detail=False, methods=["get", "post"], url_path="trial")
    def trial(self, request) -> Response:
        """The free trial of the first hosting order (one per account).

        GET says whether this customer can start it; POST starts it for ``plan_code``
        (and ``billing_cycle``, the period billed when the trial ends).
        """
        user_id = str(request.user.id)
        # the e-mail must be confirmed: one free trial per real person, not per address typed
        verified = bool(getattr(request.user, "token", {}).get("email_verified", False))
        if request.method == "GET":
            eligible, reason = services.trial_status(user_id, email_verified=verified)
            return Response(
                {
                    "eligible": eligible,
                    "reason": reason,
                    "hours": settings.TRIAL_SELF_SERVICE_HOURS,
                }
            )
        serializer = SubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cycle = data.get("billing_cycle")
        try:
            subscription = services.start_trial(
                user_id,
                data["plan_code"],
                period_months=BILLING_CYCLES[cycle] if cycle else None,
                resource_ref=data["resource_ref"],
                email_verified=verified,
            )
        except services.TrialNotAvailable as exc:
            error = Conflict(f"The free trial is not available ({exc}).")
            error.detail = {"detail": error.detail, "reason": str(exc)}
            raise error from exc
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        subscription = self.get_queryset().get(pk=subscription.pk)
        return Response(
            {"subscription": SubscriptionSerializer(subscription).data},
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        parameters=[OpenApiParameter("plan_code", str, required=True)],
        request=None,
        responses=OpenApiResponse(description="Quote: direction, amount, fits, problems"),
    )
    @action(detail=True, methods=["get", "post"], url_path="change-plan")
    def change_plan(self, request, pk=None) -> Response:
        """GET: what changing to ``plan_code`` costs and whether it fits. POST: do it."""
        subscription = self.get_object()
        source = request.query_params if request.method == "GET" else request.data
        code = str(source.get("plan_code") or "").strip()
        plan = Plan.objects.filter(code=code).first() if code else None
        if plan is None:
            raise ValidationError({"plan_code": ["Unknown plan."]})
        try:
            if request.method == "GET":
                quote = plan_change.preview(subscription, plan)
                return Response({"quote": quote.as_dict(), "plan": PlanSerializer(plan).data})
            subscription, quote, invoice = plan_change.change_plan(str(subscription.pk), plan)
        except plan_change.PlanDoesNotFit as exc:
            error = PlanDoesNotFitError(str(exc))
            # numbers stay numbers (APIException would turn every value into a string)
            error.detail = {"detail": error.detail, "problems": exc.problems}
            raise error from exc
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        subscription = self.get_queryset().get(pk=subscription.pk)
        return Response(
            {
                "subscription": SubscriptionSerializer(subscription).data,
                "quote": quote.as_dict(),
                "invoice": InvoiceSerializer(invoice).data if invoice else None,
            }
        )

    @extend_schema(request=None, responses=SubscriptionSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None) -> Response:
        subscription = self.get_object()
        subscription = services.cancel_subscription(str(subscription.pk))
        return Response(SubscriptionSerializer(subscription).data)


class InvoiceViewSet(OwnedQuerysetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = InvoiceSerializer

    def get_queryset(self) -> QuerySet:
        queryset = self.scope_queryset(
            Invoice.objects.select_related("subscription__plan").prefetch_related(
                "lines", "payments"
            )
        )
        params = self.request.query_params
        if status_filter := params.get("status"):
            queryset = queryset.filter(status__in=status_filter.split(","))
        if kind := params.get("kind"):
            queryset = queryset.filter(kind__in=kind.split(","))
        elif params.get("include_topups") != "true":
            # Top-up invoices are internal plumbing of online deposits.
            queryset = queryset.exclude(kind=Invoice.Kind.TOPUP)
        return queryset

    @extend_schema(
        request=None,
        responses={200: InvoiceSerializer, 409: OpenApiResponse(description="Insufficient funds")},
    )
    @action(detail=True, methods=["post"], url_path="pay-with-balance")
    def pay_with_balance(self, request, pk=None) -> Response:
        """Pay one of the caller's own invoices from their account balance."""
        invoice = self.get_object()
        if str(invoice.user_id) != str(request.user.id):
            raise NotFound("Invoice not found.")
        try:
            wallet.pay_invoice_with_balance(str(invoice.pk), user_id=str(request.user.id))
        except wallet.InsufficientFunds as exc:
            raise InsufficientFundsError(
                {"detail": str(exc), "shortfall": str(exc.shortfall)}
            ) from exc
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(InvoiceSerializer(self.get_queryset().get(pk=invoice.pk)).data)

    @extend_schema(
        request=RecordPaymentSerializer,
        responses={201: PaymentSerializer, 200: PaymentSerializer},
        parameters=[
            OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=True)
        ],
    )
    @action(detail=True, methods=["post"], permission_classes=[IsStaff])
    def pay(self, request, pk=None) -> Response:
        """Record a payment (staff / payment-provider callbacks). Idempotent."""
        idempotency_key = request.headers.get("Idempotency-Key")
        if not idempotency_key:
            raise ValidationError({"Idempotency-Key": "This header is required."})
        invoice = self.get_object()
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = services.record_payment(
                str(invoice.pk),
                idempotency_key=idempotency_key,
                recorded_by=str(request.user.id),
                **serializer.validated_data,
            )
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(
            PaymentSerializer(result.payment).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )


class ManagedPlanViewSet(viewsets.ModelViewSet):
    """Staff catalogue management, including hidden (inactive) plans."""

    serializer_class = ManagedPlanSerializer
    permission_classes = [IsStaff]
    lookup_field = "code"
    pagination_class = None
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self) -> QuerySet:
        queryset = Plan.objects.all()
        service_type = self.request.query_params.get("service_type")
        return queryset.filter(service_type=service_type) if service_type else queryset

    def perform_destroy(self, instance: Plan) -> None:
        if instance.subscriptions.exists():
            raise Conflict("This plan has subscriptions. Hide it instead of deleting it.")
        instance.delete()


class SettingsView(APIView):
    """Staff: how billing is configured right now (read-only; never any secret).

    Everything here is set on the server (``.env``, billing admin): the admin panel shows it
    so staff know what customers get, and does not pretend to change it.
    """

    permission_classes = [IsStaff]

    def get(self, request) -> Response:
        from apps.payments.models import PaymentProvider

        providers = [
            {"key": p.key, "name": p.name, "is_active": p.is_active}
            for p in PaymentProvider.objects.order_by("sort_order", "key")
        ]
        return Response(
            {
                "currency": settings.BILLING_CURRENCY,
                "invoice_due_days": settings.BILLING_INVOICE_DUE_DAYS,
                "providers": providers,
                "deposit_methods": [o.as_dict() for o in methods.available()],
                "wallet_min_deposit": settings.WALLET_MIN_DEPOSIT,
                "wallet_max_deposit": settings.WALLET_MAX_DEPOSIT,
                "humo": {
                    "cards": [f"**** {card[-4:]}" for card in settings.HUMO_CARDS if card],
                    "card_holder": settings.HUMO_CARD_HOLDER,
                    "auto_confirm": wallet.card_transfers_enabled(),
                    "deposit_ttl_minutes": settings.HUMO_DEPOSIT_TTL_MINUTES,
                },
            }
        )


# ------------------------------------------------------------------ wallet ---


class WalletView(APIView):
    """The caller's prepaid balance."""

    @extend_schema(responses=WalletSerializer)
    def get(self, request) -> Response:
        return Response(WalletSerializer(wallet.get_wallet(str(request.user.id))).data)


class WalletTransactionListView(generics.ListAPIView):
    """Ledger of the caller's balance (staff: ``?user_id=``)."""

    serializer_class = WalletTransactionSerializer

    def get_queryset(self) -> QuerySet:
        queryset = WalletTransaction.objects.select_related("deposit", "invoice")
        user = self.request.user
        if user.is_staff and (user_id := self.request.query_params.get("user_id")):
            return queryset.filter(user_id=user_id)
        return queryset.filter(user_id=user.id)


class WalletListView(generics.ListAPIView):
    """Staff: balances of many customers (``?user_id=a,b,c``)."""

    serializer_class = WalletSerializer
    permission_classes = [IsStaff]

    def get_queryset(self) -> QuerySet:
        queryset = Wallet.objects.order_by("-updated_at")
        if ids := [i for i in self.request.query_params.get("user_id", "").split(",") if i]:
            queryset = queryset.filter(user_id__in=ids)
        return queryset


class ServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "service_unavailable"
    default_detail = "Customer records are unavailable; try again."


class WalletAdjustView(APIView):
    """Staff: credit or debit a customer's balance by hand (``Idempotency-Key`` required).

    Every adjustment is a ledger line the customer sees (the reason is its text), carries
    the staff member's id, and is announced on the staff notice bot."""

    permission_classes = [IsStaff]

    @extend_schema(
        request=WalletAdjustSerializer,
        responses={201: WalletAdjustmentSerializer, 200: WalletAdjustmentSerializer},
        parameters=[
            OpenApiParameter("Idempotency-Key", str, OpenApiParameter.HEADER, required=True)
        ],
    )
    def post(self, request, user_id) -> Response:
        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if not idempotency_key or len(idempotency_key) > 64:
            raise ValidationError({"Idempotency-Key": "This header is required (max 64)."})
        serializer = WalletAdjustSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            customer = customers.lookup(str(user_id))
        except customers.LookupFailed as exc:
            raise ServiceUnavailable() from exc
        if not customer.found:
            raise NotFound("No such customer.")
        try:
            result = wallet.adjust_balance(
                str(user_id),
                amount=serializer.signed_amount(),
                reason=serializer.validated_data["reason"],
                staff_id=str(request.user.id),
                staff_email=str(request.user.token.get("email", "")),
                idempotency_key=idempotency_key,
            )
        except wallet.InsufficientFunds as exc:
            raise InsufficientFundsError(
                "The balance is too low for this debit (it cannot go below zero)."
            ) from exc
        except services.BillingError as exc:
            raise ValidationError({"amount": str(exc)}) from exc
        data = WalletAdjustmentSerializer(
            {"entry": result.entry, "wallet": wallet.get_wallet(str(user_id))}
        ).data
        return Response(
            data, status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
        )


def _start_topup_checkout(deposit: Deposit):
    """Open a checkout for the top-up invoice: the method's own provider, else the aggregator."""
    candidates = [deposit.method]
    fallback = settings.WALLET_FALLBACK_PROVIDER
    if fallback and fallback != deposit.method:
        candidates.append(fallback)
    for key in candidates:
        try:
            return key, payments.start_checkout(deposit.invoice, key)
        except payments.ProviderUnavailable:
            continue
    raise ProviderUnavailableError()


class DepositViewSet(
    OwnedQuerysetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Balance top-ups. Customers see their own; staff review manual transfers."""

    serializer_class = DepositSerializer

    def get_queryset(self) -> QuerySet:
        queryset = self.scope_queryset(
            Deposit.objects.defer("receipt").select_related("card_transfer")
        )
        params = self.request.query_params
        if status_filter := params.get("status"):
            queryset = queryset.filter(status__in=status_filter.split(","))
        if channel := params.get("channel"):
            queryset = queryset.filter(channel__in=channel.split(","))
        return queryset

    @extend_schema(
        request={
            "multipart/form-data": DepositCreateSerializer,
            "application/json": DepositCreateSerializer,
        },
        responses={201: DepositCreatedSerializer},
    )
    def create(self, request) -> Response:
        serializer = DepositCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user_id = str(request.user.id)
        checkout = transfer = None
        try:
            if is_card_transfer(data):
                deposit = wallet.create_card_transfer_deposit(user_id, amount=data["amount"])
                transfer = {
                    "card_number": deposit.destination,
                    "card_holder": settings.HUMO_CARD_HOLDER,
                    "amount": deposit.amount,
                    "currency": deposit.currency,
                    "expires_at": deposit.expires_at,
                }
            elif data["method"] in Deposit.MANUAL_METHODS:
                receipt = data["receipt"]
                deposit = wallet.create_manual_deposit(
                    user_id,
                    amount=data["amount"],
                    method=data["method"],
                    receipt=receipt.read(),
                    receipt_name=receipt.name or "receipt",
                    receipt_content_type=receipt.content_type or "",
                    payer_account=data["payer_account"],
                    comment=data["comment"],
                )
            else:
                # Committed first: no database locks are held during the provider call.
                deposit = wallet.create_online_deposit(
                    user_id, amount=data["amount"], method=data["method"]
                )
                try:
                    provider_key, session = _start_topup_checkout(deposit)
                except Exception:
                    wallet.abandon_online_deposit(str(deposit.pk))
                    raise
                checkout = {
                    "provider": provider_key,
                    "account": session.account,
                    "payment_url": session.payment_url,
                }
        except wallet.InvalidReceipt as exc:
            raise ValidationError({"receipt": str(exc)}) from exc
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        except payments.PaymentError as exc:
            raise Conflict(str(exc)) from exc
        except ProviderMisconfigured as exc:
            logger.error("top-up with misconfigured provider: %s", exc)
            raise BadGateway("Payment provider is not configured.") from exc
        except ProviderError as exc:
            logger.warning("top-up checkout failed: %s", exc)
            raise BadGateway() from exc

        deposit = Deposit.objects.defer("receipt").get(pk=deposit.pk)
        return Response(
            DepositCreatedSerializer(
                {"deposit": deposit, "checkout": checkout, "transfer": transfer}
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(responses={(200, "image/*"): OpenApiResponse(description="Receipt image")})
    @extend_schema(responses=DepositOptionsSerializer)
    @action(detail=False, methods=["get"])
    def options(self, request) -> Response:
        """The deposit methods customers can use now, with their limits."""
        options = methods.available()
        humo = next((o for o in options if o.method == Deposit.Method.HUMO), None)
        data = {
            "currency": settings.BILLING_CURRENCY,
            "min_amount": settings.WALLET_MIN_DEPOSIT,
            "max_amount": settings.WALLET_MAX_DEPOSIT,
            "humo_auto_confirm": bool(humo and humo.auto_confirm),
            "methods": [o.as_dict() for o in options],
            "humo_card": (
                {"number": settings.HUMO_CARDS[0], "holder": settings.HUMO_CARD_HOLDER}
                if humo and not humo.auto_confirm and settings.HUMO_CARDS
                else None
            ),
        }
        return Response(DepositOptionsSerializer(data).data)

    @action(detail=True, methods=["get"])
    def receipt(self, request, pk=None) -> HttpResponse:
        deposit = self.get_object()
        content = Deposit.objects.filter(pk=deposit.pk).values_list("receipt", flat=True).first()
        if not content:
            raise NotFound("This deposit has no receipt.")
        response = HttpResponse(bytes(content), content_type=deposit.receipt_content_type)
        response["Content-Disposition"] = f'inline; filename="{deposit.number}"'
        response["Cache-Control"] = "private, no-store"
        response["Content-Security-Policy"] = "default-src 'none'"
        return response

    @extend_schema(request=None, responses=DepositSerializer)
    @action(detail=True, methods=["post"], permission_classes=[IsStaff])
    def approve(self, request, pk=None) -> Response:
        deposit = self.get_object()
        try:
            deposit = wallet.approve_deposit(str(deposit.pk), reviewer_id=str(request.user.id))
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(DepositSerializer(Deposit.objects.defer("receipt").get(pk=deposit.pk)).data)

    @extend_schema(request=DepositRejectSerializer, responses=DepositSerializer)
    @action(detail=True, methods=["post"], permission_classes=[IsStaff])
    def reject(self, request, pk=None) -> Response:
        serializer = DepositRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        deposit = self.get_object()
        try:
            deposit = wallet.reject_deposit(
                str(deposit.pk),
                reviewer_id=str(request.user.id),
                reason=serializer.validated_data["reason"],
            )
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(DepositSerializer(Deposit.objects.defer("receipt").get(pk=deposit.pk)).data)


class CardTransferViewSet(viewsets.ReadOnlyModelViewSet):
    """Staff: transfers @HUMOcardbot reported, and crediting the ones the bot
    could not match to a deposit on its own (``?status=unmatched``)."""

    serializer_class = CardTransferSerializer
    permission_classes = [IsStaff]

    def get_queryset(self) -> QuerySet:
        queryset = CardTransfer.objects.select_related("deposit").order_by("-received_at")
        if status_filter := self.request.query_params.get("status"):
            queryset = queryset.filter(status__in=status_filter.split(","))
        return queryset

    @extend_schema(request=CardTransferAssignSerializer, responses=CardTransferSerializer)
    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None) -> Response:
        serializer = CardTransferAssignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        transfer = self.get_object()
        try:
            transfer = wallet.assign_card_transfer(
                str(transfer.pk),
                deposit_id=str(serializer.validated_data["deposit"]),
                reviewer_id=str(request.user.id),
            )
        except Deposit.DoesNotExist as exc:
            raise ValidationError({"deposit": "No such deposit."}) from exc
        except services.BillingError as exc:
            raise Conflict(str(exc)) from exc
        return Response(
            CardTransferSerializer(
                CardTransfer.objects.select_related("deposit").get(pk=transfer.pk)
            ).data
        )
