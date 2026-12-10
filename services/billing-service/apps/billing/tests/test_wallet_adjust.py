"""Staff credit and debit a customer's balance by hand (admin panel)."""

import uuid
from decimal import Decimal

import pytest
from django.conf import settings
from rest_framework.test import APIClient

from apps.billing.models import Wallet, WalletTransaction
from apps.notices import customers, render, stream

from .conftest import event_types, make_token

pytestmark = pytest.mark.django_db(transaction=True)


def url(user_id):
    return f"/api/v1/billing/wallets/{user_id}/adjust"


@pytest.fixture
def staff_id():
    return str(uuid.uuid4())


@pytest.fixture
def staff(staff_id):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(staff_id, 'staff')}")
    return client


@pytest.fixture(autouse=True)
def known_customer(monkeypatch, customer_id):
    person = customers.Customer(user_id=customer_id, email="vali@mail.uz", full_name="Vali")
    monkeypatch.setattr(
        customers,
        "lookup",
        lambda uid: person if uid == customer_id else customers.Customer(uid, found=False),
    )
    return person


def adjust(client, user_id, direction="credit", amount="12000", reason="Bonus", key=None):
    return client.post(
        url(user_id),
        {"direction": direction, "amount": amount, "reason": reason},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key or uuid.uuid4().hex,
    )


def balance(user_id):
    return Wallet.objects.get(user_id=user_id).balance


def test_staff_credit_then_debit(staff, staff_id, customer_id, fake_redis):
    r = adjust(staff, customer_id, amount="12000", reason="  Kompensatsiya   uchun ")
    assert r.status_code == 201, r.content
    assert r.data["wallet"]["balance"] == "12000.00"
    line = r.data["transaction"]
    assert line["kind"] == "adjustment" and line["amount"] == "12000.00"
    assert line["description"] == "Kompensatsiya uchun"  # what the customer reads
    entry = WalletTransaction.objects.get(pk=line["id"])
    assert str(entry.created_by) == staff_id

    r = adjust(staff, customer_id, direction="debit", amount="2000", reason="Xato tuzatildi")
    assert r.status_code == 201 and r.data["wallet"]["balance"] == "10000.00"
    assert r.data["transaction"]["amount"] == "-2000.00"
    assert balance(customer_id) == Decimal("10000")
    assert event_types(fake_redis).count("wallet.adjusted") == 2


def test_customer_sees_the_line_in_their_ledger(staff, customer_client, customer_id):
    adjust(staff, customer_id, amount="5000", reason="Sovg'a")
    lines = customer_client.get("/api/v1/billing/wallet/transactions").json()
    lines = lines["results"] if isinstance(lines, dict) else lines
    assert [(x["kind"], x["amount"], x["description"]) for x in lines] == [
        ("adjustment", "5000.00", "Sovg'a")
    ]
    assert customer_client.get("/api/v1/billing/wallet").json()["balance"] == "5000.00"


def test_debit_never_takes_the_balance_below_zero(staff, customer_id):
    adjust(staff, customer_id, amount="1000")
    r = adjust(staff, customer_id, direction="debit", amount="1500")
    assert r.status_code == 409 and r.json()["error"]["code"] == "insufficient_funds"
    assert balance(customer_id) == Decimal("1000")


def test_a_repeated_request_posts_once(staff, customer_id):
    first = adjust(staff, customer_id, key="click-1")
    again = adjust(staff, customer_id, key="click-1")
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.data["transaction"]["id"] == first.data["transaction"]["id"]
    assert balance(customer_id) == Decimal("12000")
    # the same key for a different amount is a mistake, not a repeat
    assert adjust(staff, customer_id, amount="99", key="click-1").status_code == 400
    assert WalletTransaction.objects.count() == 1


@pytest.mark.parametrize(
    "body",
    [
        {"direction": "credit", "amount": "0", "reason": "abc"},
        {"direction": "credit", "amount": "-5", "reason": "abc"},
        {"direction": "credit", "amount": "100", "reason": ""},
        {"direction": "credit", "amount": "100", "reason": "  "},
        {"direction": "gift", "amount": "100", "reason": "abc"},
        {"direction": "credit", "amount": "50000001", "reason": "abc"},
    ],
)
def test_invalid_requests_change_nothing(staff, customer_id, body):
    r = staff.post(url(customer_id), body, format="json", HTTP_IDEMPOTENCY_KEY="k")
    assert r.status_code == 400
    assert not WalletTransaction.objects.exists()


def test_idempotency_key_is_required(staff, customer_id):
    r = staff.post(url(customer_id), {"direction": "credit", "amount": "1", "reason": "abc"})
    assert r.status_code == 400 and not WalletTransaction.objects.exists()


def test_unknown_customer_is_404(staff):
    assert adjust(staff, str(uuid.uuid4())).status_code == 404
    assert not Wallet.objects.exists()


def test_auth_service_down_is_503(staff, customer_id, monkeypatch):
    def down(uid):
        raise customers.LookupFailed("ConnectionError")

    monkeypatch.setattr(customers, "lookup", down)
    assert adjust(staff, customer_id).status_code == 503
    assert not WalletTransaction.objects.exists()


def test_customers_cannot_adjust(customer_client, customer_id):
    assert adjust(customer_client, customer_id).status_code == 403
    assert APIClient().post(url(customer_id), {}).status_code == 401
    assert not WalletTransaction.objects.exists()


def test_the_notice_bot_announces_who_and_why(staff, customer_id, fake_redis):
    adjust(staff, customer_id, amount="12000", reason="<b>Bonus</b>")
    adjust(staff, customer_id, direction="debit", amount="2000", reason="Qaytarildi")
    texts = [
        render.render(stream.decode(fields))
        for _, fields in fake_redis.xrange(settings.EVENTS_STREAM)
        if fields[b"type"] == b"wallet.adjusted"
    ]
    assert "Balans qo'lda to'ldirildi" in texts[0] and "+12 000 so'm" in texts[0]
    assert "&lt;b&gt;Bonus&lt;/b&gt;" in texts[0] and "Yangi balans: <b>12 000 so'm" in texts[0]
    assert "Balansdan qo'lda yechildi" in texts[1] and "−2 000 so'm" in texts[1]
    assert "10 000 so'm" in texts[1] and "@example.com" in texts[1]  # the staff member
