"""Topping up the balance through CHECKOUT.UZ, end to end through the API."""

import pytest

from apps.billing.models import Deposit, Invoice

from .test_checkout import CONFIG, FakeCheckoutApi, FakeResponse, notify

pytestmark = pytest.mark.django_db

DEPOSITS = "/api/v1/billing/deposits"
OPTIONS = f"{DEPOSITS}/options"
WALLET = "/api/v1/billing/wallet"


@pytest.fixture(autouse=True)
def offered(settings):
    settings.WALLET_DEPOSIT_METHODS = ["checkout", "humo"]
    settings.HUMO_CARDS = []


@pytest.fixture
def api(monkeypatch):
    fake = FakeCheckoutApi()
    monkeypatch.setattr("apps.payments.providers.checkout.requests.post", fake)
    return fake


@pytest.fixture
def checkout(enable_provider):
    return enable_provider("checkout", **CONFIG)


def _topup(client, amount="100000", method="checkout"):
    return client.post(DEPOSITS, {"amount": amount, "method": method}, format="json")


def test_options_offer_checkout_only_while_it_is_active(customer_client, enable_provider):
    methods = lambda: [m["method"] for m in customer_client.get(OPTIONS).json()["methods"]]  # noqa: E731

    assert methods() == ["humo"]
    enable_provider("checkout", **CONFIG)
    body = customer_client.get(OPTIONS).json()
    assert [m["method"] for m in body["methods"]] == ["checkout", "humo"]
    assert body["methods"][0] == {
        "method": "checkout",
        "kind": "online",
        "auto_confirm": True,
        "min_amount": "1000.00",
        "max_amount": "10000000.00",  # CHECKOUT.UZ's own limit, below the wallet's 50M
    }


def test_humo_without_auto_confirm_shows_the_card_to_pay_to(customer_client, settings):
    settings.HUMO_CARDS = ["9860123412341234"]
    settings.HUMO_CARD_HOLDER = "XOSTING NET MCHJ"
    from apps.billing.models import HumoAutoPaySettings

    row = HumoAutoPaySettings.load()
    row.is_enabled = False
    row.save()

    body = customer_client.get(OPTIONS).json()

    assert body["humo_auto_confirm"] is False
    assert body["methods"][0]["auto_confirm"] is False
    assert body["humo_card"] == {"number": "9860123412341234", "holder": "XOSTING NET MCHJ"}


@pytest.mark.parametrize("method", ["payme", "click", "uzum", "paynet", "uzcard", "visa", "ton"])
def test_methods_not_offered_are_refused(customer_client, checkout, api, method):
    response = _topup(customer_client, method=method)

    assert response.status_code == 400
    assert "not available" in str(response.json()["error"]["details"]["method"])
    assert not Deposit.objects.exists()
    assert api.calls == []


def test_amount_above_checkout_limit_is_refused_before_anything_is_created(
    customer_client, checkout, api
):
    response = _topup(customer_client, amount="10000001")

    assert response.status_code == 400
    assert "10000000" in str(response.json()["error"]["details"]["amount"])
    assert not Deposit.objects.exists()
    assert api.calls == []


def test_checkout_topup_credits_the_wallet_after_the_paid_webhook(
    client, customer_client, checkout, api
):
    api.amount = 100000
    response = _topup(customer_client)

    assert response.status_code == 201, response.content
    body = response.json()
    assert body["checkout"]["provider"] == "checkout"
    assert body["checkout"]["payment_url"] == "https://checkout.uz/pay/78144b2f"
    assert body["deposit"]["method"] == "checkout"
    assert body["deposit"]["status"] == "pending"
    sent = api.calls[0]
    assert sent["url"] == "https://checkout.uz/api/v2/create_payment"
    assert sent["headers"]["Authorization"] == "Bearer shop-key"
    assert sent["json"]["amount"] == 100000
    assert sent["json"]["return_url"].startswith("https://")
    assert customer_client.get(WALLET).json()["balance"] == "0.00"

    api.status = "paid"
    assert notify(client).status_code == 200
    assert notify(client).status_code == 200  # duplicate delivery

    assert customer_client.get(WALLET).json()["balance"] == "100000.00"
    deposit = Deposit.objects.get()
    assert deposit.status == Deposit.Status.APPROVED
    assert deposit.invoice.status == Invoice.Status.PAID


def test_checkout_api_failure_closes_the_topup(customer_client, checkout, monkeypatch):
    monkeypatch.setattr(
        "apps.payments.providers.checkout.requests.post",
        lambda *a, **k: FakeResponse({"error": "Unauthorized"}, 401),
    )
    response = _topup(customer_client)

    assert response.status_code == 502
    deposit = Deposit.objects.get()
    assert deposit.status == Deposit.Status.REJECTED
    assert deposit.invoice.status == Invoice.Status.VOID
    assert customer_client.get(WALLET).json()["balance"] == "0.00"
