"""Auto-confirmed HUMO card transfers: unique amounts, matching and the listener."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.utils import timezone
from humo_auto_pay import parse_message

from apps.billing import humo, services, wallet
from apps.billing.models import CardTransfer, Deposit, HumoAutoPaySettings, WalletTransaction

from .conftest import event_types

pytestmark = pytest.mark.django_db(transaction=True)

CARD = "9860123456781234"
DEPOSITS = "/api/v1/billing/deposits"
WALLET = "/api/v1/billing/wallet"


def humo_message(amount: str, last4: str = "1234") -> str:
    """A real @HUMOcardbot top-up notification layout."""
    return (
        "🎉 To'ldirish\n"
        f"➕ {amount} UZS\n"
        "📍 UB Visa to Humo P2P>\n"
        f"💳 HUMOCARD *{last4}\n"
        "🕓 15:55 27.11.2026\n"
        "💰 412.350,00 UZS"
    )


@pytest.fixture(autouse=True)
def humo_settings(settings):
    settings.HUMO_CARDS = [CARD]
    settings.HUMO_CARD_HOLDER = "XOSTING NET MCHJ"
    settings.HUMO_DEPOSIT_TTL_MINUTES = 30
    settings.HUMO_MATCH_GRACE_MINUTES = 30
    settings.HUMO_AMOUNT_SUFFIX_MAX = 999
    return settings


def _start(client, amount="100000"):
    return client.post(DEPOSITS, {"amount": amount, "method": "humo"}, format="json")


def _transfer(amount, *, message_id=1, last4="1234", received_at=None):
    return wallet.record_card_transfer(
        source=CardTransfer.Source.HUMO,
        message_id=message_id,
        amount=Decimal(amount),
        currency="UZS",
        card_last4=last4,
        received_at=received_at or timezone.now(),
    )


# ----------------------------------------------------------------- API ---


def test_humo_deposit_without_receipt_gets_a_unique_amount_and_card(customer_client):
    response = _start(customer_client)

    assert response.status_code == 201, response.content
    body = response.json()
    deposit, transfer = body["deposit"], body["transfer"]
    assert body["checkout"] is None
    assert deposit["channel"] == "auto"
    assert deposit["status"] == "pending"
    assert deposit["has_receipt"] is False
    assert Decimal("100001") <= Decimal(deposit["amount"]) <= Decimal("100999")
    assert transfer == {
        "card_number": CARD,
        "card_holder": "XOSTING NET MCHJ",
        "amount": deposit["amount"],
        "currency": "UZS",
        "expires_at": deposit["expires_at"],
    }


def test_humo_still_requires_a_receipt_when_auto_confirmation_is_off(
    customer_client, humo_settings
):
    humo_settings.HUMO_CARDS = []

    response = _start(customer_client)

    assert response.status_code == 400
    assert "receipt" in response.json()["error"]["details"]


def test_pending_amounts_on_a_card_never_collide(customer_id, humo_settings):
    humo_settings.HUMO_AMOUNT_SUFFIX_MAX = 3
    amounts = {
        wallet.create_card_transfer_deposit(customer_id, amount=Decimal("50000")).amount
        for _ in range(3)
    }

    assert amounts == {Decimal("50001"), Decimal("50002"), Decimal("50003")}
    with pytest.raises(services.BillingError):
        wallet.create_card_transfer_deposit(customer_id, amount=Decimal("50000"))


# ------------------------------------------------------------ matching ---


def test_exact_transfer_credits_the_wallet_once(customer_client, fake_redis):
    deposit = _start(customer_client).json()["deposit"]

    first = _transfer(deposit["amount"], message_id=42)
    again = _transfer(deposit["amount"], message_id=42)

    assert first.status == CardTransfer.Status.MATCHED
    assert again.pk == first.pk
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]
    assert WalletTransaction.objects.count() == 1
    approved = Deposit.objects.get(pk=deposit["id"])
    assert approved.status == Deposit.Status.APPROVED
    assert approved.payer_account == "*1234"
    assert event_types(fake_redis) == ["deposit.created", "deposit.approved"]


@pytest.mark.parametrize(
    ("amount_delta", "last4", "minutes_before_deposit"),
    [
        (Decimal("1"), "1234", 0),  # wrong amount
        (Decimal("0"), "9999", 0),  # another card
        (Decimal("0"), "1234", 10),  # sent before the deposit existed
    ],
)
def test_transfers_that_do_not_fit_are_kept_unmatched(
    customer_client, amount_delta, last4, minutes_before_deposit
):
    deposit = _start(customer_client).json()["deposit"]
    received_at = timezone.now() - timedelta(minutes=minutes_before_deposit)

    transfer = _transfer(
        Decimal(deposit["amount"]) + amount_delta, last4=last4, received_at=received_at
    )

    assert transfer.status == CardTransfer.Status.UNMATCHED
    assert transfer.deposit is None
    assert customer_client.get(WALLET).json()["balance"] == "0.00"
    assert Deposit.objects.get(pk=deposit["id"]).status == Deposit.Status.PENDING


def test_staff_can_settle_an_auto_deposit_and_a_late_transfer_is_not_double_counted(
    customer_client, staff_client
):
    deposit = _start(customer_client).json()["deposit"]

    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/approve").status_code == 200
    late = _transfer(deposit["amount"])

    assert late.status == CardTransfer.Status.UNMATCHED
    assert WalletTransaction.objects.count() == 1


def test_unpaid_deposits_expire_only_after_the_grace_period(customer_id):
    deposit = wallet.create_card_transfer_deposit(customer_id, amount=Decimal("70000"))
    in_grace = deposit.expires_at + timedelta(minutes=29)
    past_grace = deposit.expires_at + timedelta(minutes=31)

    assert wallet.expire_card_transfer_deposits(now=in_grace) == 0
    assert wallet.expire_card_transfer_deposits(now=past_grace) == 1
    deposit.refresh_from_db()
    assert deposit.status == Deposit.Status.REJECTED
    assert deposit.reject_reason == "The transfer was not received in time."


# ------------------------------------------------------ admin switch ---

OPTIONS = f"{DEPOSITS}/options"


def _switch(enabled: bool) -> None:
    settings_row = HumoAutoPaySettings.load()
    settings_row.is_enabled = enabled
    settings_row.save()


def test_deposit_options_report_auto_confirmation(customer_client):
    body = customer_client.get(OPTIONS).json()

    assert body == {
        "currency": "UZS",
        "min_amount": "1000.00",
        "max_amount": "50000000.00",
        "humo_auto_confirm": True,
    }


def test_switching_humo_auto_pay_off_falls_back_to_receipts(customer_client, customer_id):
    _switch(False)

    assert customer_client.get(OPTIONS).json()["humo_auto_confirm"] is False
    response = _start(customer_client)
    assert response.status_code == 400
    assert "receipt" in response.json()["error"]["details"]
    with pytest.raises(services.BillingError):
        wallet.create_card_transfer_deposit(customer_id, amount=Decimal("100000"))


def test_auto_confirmation_needs_cards_even_when_switched_on(customer_client, humo_settings):
    humo_settings.HUMO_CARDS = []

    assert HumoAutoPaySettings.load().is_enabled is True
    assert customer_client.get(OPTIONS).json()["humo_auto_confirm"] is False


def test_pending_deposit_is_still_credited_after_switching_off(customer_client):
    deposit = _start(customer_client).json()["deposit"]
    _switch(False)

    transfer = _transfer(deposit["amount"])

    assert transfer.status == CardTransfer.Status.MATCHED
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]


def test_settings_row_is_a_singleton():
    first = HumoAutoPaySettings.load()
    HumoAutoPaySettings(is_enabled=False).save()

    assert HumoAutoPaySettings.objects.count() == 1
    first.refresh_from_db()
    assert first.is_enabled is False


def test_admin_can_toggle_humo_auto_pay(admin_client):
    changelist = admin_client.get("/api/v1/billing/admin/billing/humoautopaysettings/")
    assert changelist.status_code == 302
    change_url = changelist["Location"]

    page = admin_client.get(change_url)
    assert page.status_code == 200
    assert b"9860 **** **** 1234" in page.content

    response = admin_client.post(change_url, {"is_enabled": ""})
    assert response.status_code == 302
    assert HumoAutoPaySettings.load().is_enabled is False


# ------------------------------------------------------------ listener ---


def test_bot_notification_is_parsed_and_credits_the_deposit(customer_client):
    deposit = _start(customer_client).json()["deposit"]
    amount = Decimal(deposit["amount"])
    text = humo_message(f"{int(amount):,}".replace(",", ".") + ",00")
    parsed = parse_message(text)

    transfer = humo._record_sync(parsed, message_id=7, received_at=timezone.now(), raw_text=text)

    assert transfer.status == CardTransfer.Status.MATCHED
    assert transfer.amount == amount
    assert transfer.performed_at.utcoffset() == timedelta(hours=5)  # Tashkent time
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]


def test_backfill_records_only_credits_to_our_cards(customer_client, monkeypatch):
    deposit = _start(customer_client).json()["deposit"]
    amount = f"{int(Decimal(deposit['amount'])):,}".replace(",", ".") + ",00"
    now = timezone.now()
    messages = [  # newest first, as Telegram returns them
        SimpleNamespace(id=3, raw_text="Menu", date=now),
        SimpleNamespace(id=2, raw_text=humo_message(amount, last4="9999"), date=now),
        SimpleNamespace(id=1, raw_text=humo_message(amount), date=now),
    ]

    async def iter_messages(_bot, limit):
        for message in messages[:limit]:
            yield message

    async def record_inline(credit, **kwargs):  # same thread: in-memory SQLite
        return humo._record_sync(credit, **kwargs)

    monkeypatch.setattr(humo, "_record", record_inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    listener = object.__new__(humo.HumoListener)
    listener.cards = {"1234"}
    listener.humo = SimpleNamespace(client=SimpleNamespace(iter_messages=iter_messages))

    assert asyncio.run(listener.backfill()) == 1
    assert asyncio.run(listener.backfill()) == 1  # replay is harmless
    assert CardTransfer.objects.count() == 1
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]


def test_listener_refuses_to_start_without_credentials(humo_settings):
    humo_settings.HUMO_TG_SESSION = ""

    with pytest.raises(humo.ListenerNotConfigured, match="HUMO_TG_SESSION"):
        humo.HumoListener()
