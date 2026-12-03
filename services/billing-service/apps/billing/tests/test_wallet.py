import uuid
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from apps.billing import services, wallet
from apps.billing.models import Deposit, Invoice, Plan, Subscription, Wallet, WalletTransaction

from .conftest import event_types, make_token

pytestmark = pytest.mark.django_db(transaction=True)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
DEPOSITS = "/api/v1/billing/deposits"


@pytest.fixture(autouse=True)
def every_method(settings):
    """These tests cover the wallet itself, for every method it supports."""
    settings.WALLET_DEPOSIT_METHODS = [m.value for m in Deposit.Method]


def _receipt(content=PNG, name="check.png", content_type="image/png"):
    return SimpleUploadedFile(name, content, content_type=content_type)


def _manual_deposit(client, amount="150000", method="humo", receipt=None):
    return client.post(
        DEPOSITS,
        {
            "amount": amount,
            "method": method,
            "receipt": receipt or _receipt(),
            "payer_account": "9860 **** **** 4321",
        },
        format="multipart",
    )


def _approve(staff_client, deposit_id):
    return staff_client.post(f"{DEPOSITS}/{deposit_id}/approve")


def test_manual_deposit_is_pending_until_staff_approve_it(
    customer_client, customer_id, staff_client, fake_redis
):
    created = _manual_deposit(customer_client)
    assert created.status_code == 201, created.content
    deposit = created.json()["deposit"]
    assert deposit["status"] == "pending"
    assert deposit["has_receipt"] is True
    assert deposit["number"].startswith("DEP-")
    assert customer_client.get("/api/v1/billing/wallet").json()["balance"] == "0.00"

    approved = _approve(staff_client, deposit["id"])
    assert approved.status_code == 200, approved.content
    assert approved.json()["status"] == "approved"

    assert customer_client.get("/api/v1/billing/wallet").json()["balance"] == "150000.00"
    ledger = customer_client.get("/api/v1/billing/wallet/transactions").json()["results"]
    assert [(row["kind"], row["amount"]) for row in ledger] == [("deposit", "150000.00")]
    assert event_types(fake_redis) == ["deposit.created", "deposit.approved"]


def test_a_deposit_cannot_be_approved_twice_or_by_customers(customer_client, staff_client):
    deposit_id = _manual_deposit(customer_client).json()["deposit"]["id"]

    assert customer_client.post(f"{DEPOSITS}/{deposit_id}/approve").status_code == 403
    assert _approve(staff_client, deposit_id).status_code == 200
    assert _approve(staff_client, deposit_id).status_code == 409
    assert WalletTransaction.objects.count() == 1


def test_rejected_deposit_keeps_the_balance_and_records_the_reason(
    customer_client, customer_id, staff_client
):
    deposit_id = _manual_deposit(customer_client).json()["deposit"]["id"]

    response = staff_client.post(
        f"{DEPOSITS}/{deposit_id}/reject", {"reason": "Receipt is unreadable"}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["reject_reason"] == "Receipt is unreadable"
    assert wallet.get_wallet(customer_id).balance == Decimal("0")


@pytest.mark.parametrize(
    ("receipt", "error"),
    [
        (None, "required"),
        (_receipt(b"%PDF-1.7 not an image", "x.png"), "JPEG or PNG"),
        (_receipt(PNG, "x.gif", "image/gif"), "JPEG or PNG"),
    ],
)
def test_manual_deposit_requires_a_real_image_receipt(customer_client, receipt, error):
    payload = {"amount": "50000", "method": "uzcard"}
    if receipt is not None:
        payload["receipt"] = receipt
    response = customer_client.post(DEPOSITS, payload, format="multipart")

    assert response.status_code == 400
    assert error in str(response.json()["error"]["details"]["receipt"])
    assert not Deposit.objects.exists()


def test_receipt_is_visible_to_owner_and_staff_only(customer_client, staff_client):
    deposit_id = _manual_deposit(customer_client).json()["deposit"]["id"]
    stranger = APIClient()
    stranger.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(str(uuid.uuid4()))}")

    own = customer_client.get(f"{DEPOSITS}/{deposit_id}/receipt")
    assert own.status_code == 200
    assert own["Content-Type"] == "image/png"
    assert own.content == PNG
    assert staff_client.get(f"{DEPOSITS}/{deposit_id}/receipt").status_code == 200
    assert stranger.get(f"{DEPOSITS}/{deposit_id}/receipt").status_code == 404


def test_amount_limits_are_enforced(customer_client):
    response = _manual_deposit(customer_client, amount="10")

    assert response.status_code == 400
    assert "between 1000 and 50000000" in str(response.json()["error"]["details"]["amount"])
    assert not Deposit.objects.exists()
    with pytest.raises(services.BillingError):  # the wallet checks it too
        wallet.create_online_deposit(str(uuid.uuid4()), amount=Decimal("10"), method="click")


def test_paying_an_invoice_from_the_balance_activates_the_subscription(
    customer_client, customer_id, staff_client, plan
):
    deposit_id = _manual_deposit(customer_client, amount="50000").json()["deposit"]["id"]
    _approve(staff_client, deposit_id)
    invoice_id = customer_client.post(
        "/api/v1/billing/subscriptions", {"plan_code": plan.code}, format="json"
    ).json()["invoice"]["id"]

    response = customer_client.post(f"/api/v1/billing/invoices/{invoice_id}/pay-with-balance")

    assert response.status_code == 200, response.content
    assert response.json()["status"] == "paid"
    assert response.json()["payment_provider"] == "balance"
    assert Subscription.objects.get().status == Subscription.Status.ACTIVE
    assert wallet.get_wallet(customer_id).balance == Decimal("21000.00")

    again = customer_client.post(f"/api/v1/billing/invoices/{invoice_id}/pay-with-balance")
    assert again.status_code == 409
    assert wallet.get_wallet(customer_id).balance == Decimal("21000.00")


def test_insufficient_balance_reports_the_shortfall(customer_client, plan):
    invoice_id = customer_client.post(
        "/api/v1/billing/subscriptions", {"plan_code": plan.code}, format="json"
    ).json()["invoice"]["id"]

    response = customer_client.post(f"/api/v1/billing/invoices/{invoice_id}/pay-with-balance")

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "insufficient_funds"
    assert error["details"]["shortfall"] == "29000.00"
    assert Invoice.objects.get().status == Invoice.Status.OPEN


def test_yearly_cycle_uses_the_annual_price(customer_client, db):
    plan = Plan.objects.create(
        code="hosting-business",
        name="Business",
        service_type="hosting",
        price=Decimal("29000"),
        annual_price=Decimal("278400"),
        period_months=1,
    )

    response = customer_client.post(
        "/api/v1/billing/subscriptions",
        {"plan_code": plan.code, "billing_cycle": "yearly", "resource_ref": "Shop.UZ"},
        format="json",
    )

    assert response.status_code == 201, response.content
    body = response.json()
    assert body["subscription"]["period_months"] == 12
    assert body["subscription"]["resource_ref"] == "shop.uz"
    assert body["invoice"]["total"] == "278400.00"
    assert "shop.uz" in body["invoice"]["lines"][0]["description"]


def test_yearly_cycle_is_rejected_without_an_annual_price(customer_client, plan):
    response = customer_client.post(
        "/api/v1/billing/subscriptions",
        {"plan_code": plan.code, "billing_cycle": "yearly"},
        format="json",
    )
    assert response.status_code == 409


def test_online_method_without_an_active_provider_is_not_offered(customer_client):
    response = customer_client.post(
        DEPOSITS, {"amount": "100000", "method": "payme"}, format="json"
    )

    assert response.status_code == 400
    assert "not available" in str(response.json()["error"]["details"]["method"])
    assert not Deposit.objects.exists()


def test_online_deposit_is_closed_when_the_provider_goes_away(customer_client, monkeypatch):
    """Offered when checked, gone when the checkout starts (disabled meanwhile)."""
    from apps.billing import methods

    monkeypatch.setattr(
        methods,
        "option_for",
        lambda m: methods.MethodOption(m, methods.ONLINE, True, Decimal(1000), Decimal(10**7)),
    )
    response = customer_client.post(
        DEPOSITS, {"amount": "100000", "method": "payme"}, format="json"
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "provider_unavailable"
    deposit = Deposit.objects.get()
    assert deposit.status == Deposit.Status.REJECTED
    assert deposit.invoice.status == Invoice.Status.VOID


def test_paid_topup_invoice_credits_the_wallet_once(customer_id):
    deposit = wallet.create_online_deposit(customer_id, amount=Decimal("75000"), method="click")

    for _ in range(2):  # a replayed provider callback must not credit twice
        services.record_payment(
            str(deposit.invoice_id),
            amount=Decimal("75000"),
            provider="click",
            idempotency_key="click:42",
            provider_transaction_id="42",
        )

    deposit.refresh_from_db()
    assert deposit.status == Deposit.Status.APPROVED
    assert Wallet.objects.get(user_id=customer_id).balance == Decimal("75000")
    assert WalletTransaction.objects.count() == 1


def test_topups_are_hidden_from_the_invoice_list(customer_client, customer_id):
    wallet.create_online_deposit(customer_id, amount=Decimal("75000"), method="click")

    assert customer_client.get("/api/v1/billing/invoices").json()["count"] == 0
    listed = customer_client.get("/api/v1/billing/invoices?include_topups=true").json()
    assert listed["count"] == 1


def test_stale_topups_expire(customer_id):
    from datetime import timedelta

    from django.utils import timezone

    deposit = wallet.create_online_deposit(customer_id, amount=Decimal("75000"), method="click")

    assert services.expire_stale_topups(timezone.now() + timedelta(days=2)) == 1
    deposit.refresh_from_db()
    assert deposit.status == Deposit.Status.REJECTED
    assert deposit.invoice.status == Invoice.Status.VOID


def test_staff_manage_the_plan_catalogue(staff_client, customer_client, plan, monkeypatch):
    presets = set()
    monkeypatch.setattr(
        "apps.billing.serializers.hosting_plan_exists", lambda code: code in presets
    )
    created = staff_client.post(
        "/api/v1/billing/manage/plans",
        {
            "name": "Mega",
            "service_type": "hosting",
            "price": "150000",
            "annual_price": "1440000",
            "features": {"disk_gb": 200},
            "is_active": False,
        },
        format="json",
    )
    assert created.status_code == 201, created.content
    code = created.json()["code"]
    assert code == "hosting-mega"
    assert (
        customer_client.post("/api/v1/billing/manage/plans", {}, format="json").status_code == 403
    )

    public = [p["code"] for p in customer_client.get("/api/v1/billing/plans").json()]
    assert code not in public

    # not on sale until the panel has a preset to create its accounts on
    refused = staff_client.patch(
        f"/api/v1/billing/manage/plans/{code}", {"is_active": True}, format="json"
    )
    assert refused.status_code == 400, refused.content
    assert code not in [p["code"] for p in customer_client.get("/api/v1/billing/plans").json()]
    presets.add(code)
    on_sale = staff_client.patch(
        f"/api/v1/billing/manage/plans/{code}", {"is_active": True}, format="json"
    )
    assert on_sale.status_code == 200, on_sale.content
    assert code in [p["code"] for p in customer_client.get("/api/v1/billing/plans").json()]

    # the limits are the panel's; name and price are billing's
    limits = staff_client.patch(
        f"/api/v1/billing/manage/plans/{code}", {"features": {"disk_gb": 500}}, format="json"
    )
    assert limits.status_code == 400, limits.content
    renamed = staff_client.patch(
        f"/api/v1/billing/manage/plans/{code}",
        {"name": "Mega+", "price": "160000", "features": {"disk_gb": 200, "ssl": True}},
        format="json",
    )
    assert renamed.status_code == 200, renamed.content

    customer_client.post("/api/v1/billing/subscriptions", {"plan_code": plan.code}, format="json")
    assert staff_client.delete(f"/api/v1/billing/manage/plans/{plan.code}").status_code == 409
    assert staff_client.delete(f"/api/v1/billing/manage/plans/{code}").status_code == 204


def test_staff_list_customer_balances(staff_client, customer_client, customer_id):
    deposit_id = _manual_deposit(customer_client).json()["deposit"]["id"]
    _approve(staff_client, deposit_id)

    rows = staff_client.get(f"/api/v1/billing/wallets?user_id={customer_id}").json()["results"]

    assert rows == [
        {
            "user_id": customer_id,
            "balance": "150000.00",
            "currency": "UZS",
            "updated_at": rows[0]["updated_at"],
        }
    ]
    assert customer_client.get("/api/v1/billing/wallets").status_code == 403


def test_staff_see_the_billing_settings_without_secrets(staff_client, customer_client, settings):
    from apps.payments.models import PaymentProvider

    PaymentProvider.objects.update_or_create(
        key="checkout",
        defaults={"name": "CHECKOUT.UZ", "is_active": True, "config": {"api_key": "s3cret"}},
    )
    settings.HUMO_CARDS = ["9860123412345678"]

    response = staff_client.get("/api/v1/billing/manage/settings")

    assert response.status_code == 200, response.content
    body = response.json()
    assert {"key": "checkout", "name": "CHECKOUT.UZ", "is_active": True} in body["providers"]
    assert body["humo"]["cards"] == ["**** 5678"]
    assert "s3cret" not in response.content.decode()
    assert "9860123412345678" not in response.content.decode()
    assert customer_client.get("/api/v1/billing/manage/settings").status_code == 403
