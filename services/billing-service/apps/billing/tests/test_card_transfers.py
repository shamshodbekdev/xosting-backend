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


# ------------------------------------------- late transfers and staff ---

CARD_TRANSFERS = "/api/v1/billing/card-transfers"


def _expired_deposit(client, amount="100000"):
    deposit = _start(client, amount).json()["deposit"]
    wallet.expire_card_transfer_deposits(now=timezone.now() + timedelta(hours=2))
    assert Deposit.objects.get(pk=deposit["id"]).status == Deposit.Status.REJECTED
    return deposit


def test_late_exact_transfer_still_credits_its_expired_deposit(customer_client):
    deposit = _expired_deposit(customer_client)

    transfer = _transfer(deposit["amount"], received_at=timezone.now() + timedelta(hours=2))

    assert transfer.status == CardTransfer.Status.MATCHED
    stored = Deposit.objects.get(pk=deposit["id"])
    assert stored.status == Deposit.Status.APPROVED
    assert stored.reject_reason == ""
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]
    assert _transfer(deposit["amount"], message_id=2).status == CardTransfer.Status.UNMATCHED


def test_late_transfer_is_left_to_staff_when_two_expired_deposits_fit(customer_id, settings):
    settings.HUMO_AMOUNT_SUFFIX_MAX = 1  # every 100000 deposit becomes 100001
    first = wallet.create_card_transfer_deposit(customer_id, amount=Decimal("100000"))
    wallet.expire_card_transfer_deposits(now=timezone.now() + timedelta(hours=2))
    second = wallet.create_card_transfer_deposit(customer_id, amount=Decimal("100000"))
    wallet.expire_card_transfer_deposits(now=timezone.now() + timedelta(hours=2))
    assert first.amount == second.amount

    transfer = _transfer(first.amount, received_at=timezone.now() + timedelta(hours=2))

    assert transfer.status == CardTransfer.Status.UNMATCHED
    assert wallet.get_wallet(customer_id).balance == 0


def test_transfers_older_than_the_late_window_are_not_matched(customer_client):
    deposit = _expired_deposit(customer_client)

    transfer = _transfer(deposit["amount"], received_at=timezone.now() + timedelta(hours=25))

    assert transfer.status == CardTransfer.Status.UNMATCHED


def test_staff_can_approve_an_expired_auto_deposit_once(customer_client, staff_client):
    deposit = _expired_deposit(customer_client)
    listed = staff_client.get(f"{DEPOSITS}?channel=manual,auto&scope=all").json()["results"]
    assert [(d["id"], d["can_approve"], d["can_reject"]) for d in listed] == [
        (deposit["id"], True, False)
    ]

    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/approve").status_code == 200
    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/approve").status_code == 409
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]
    # ...and the transfer, when it turns up, does not count again
    assert _transfer(deposit["amount"]).status == CardTransfer.Status.UNMATCHED
    assert WalletTransaction.objects.count() == 1


def test_staff_cannot_reject_or_reapprove_a_deposit_staff_rejected(customer_client, staff_client):
    deposit = _start(customer_client).json()["deposit"]
    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/reject").status_code == 200

    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/approve").status_code == 409
    assert staff_client.post(f"{DEPOSITS}/{deposit['id']}/reject").status_code == 409


def test_staff_credit_a_wrong_amount_transfer_with_the_amount_received(
    customer_client, staff_client
):
    deposit = _start(customer_client).json()["deposit"]
    wrong = _transfer("100000")  # the customer dropped the unique part
    assert wrong.status == CardTransfer.Status.UNMATCHED

    unmatched = staff_client.get(f"{CARD_TRANSFERS}?status=unmatched").json()["results"]
    assert [t["id"] for t in unmatched] == [str(wrong.id)]

    response = staff_client.post(
        f"{CARD_TRANSFERS}/{wrong.id}/assign", {"deposit": deposit["id"]}, format="json"
    )

    assert response.status_code == 200, response.content
    assert response.json()["status"] == "matched"
    assert response.json()["deposit_number"] == deposit["number"]
    stored = Deposit.objects.get(pk=deposit["id"])
    assert stored.status == Deposit.Status.APPROVED
    assert stored.amount == Decimal("100000")
    assert stored.comment.startswith(f"Requested {Decimal(deposit['amount']):.0f}")
    assert customer_client.get(WALLET).json()["balance"] == "100000.00"
    again = staff_client.post(
        f"{CARD_TRANSFERS}/{wrong.id}/assign", {"deposit": deposit["id"]}, format="json"
    )
    assert again.status_code == 409


def test_transfer_cannot_be_assigned_to_another_card_or_a_settled_deposit(
    customer_client, staff_client
):
    deposit = _start(customer_client).json()["deposit"]
    other_card = _transfer(deposit["amount"], last4="9999")
    response = staff_client.post(
        f"{CARD_TRANSFERS}/{other_card.id}/assign", {"deposit": deposit["id"]}, format="json"
    )
    assert response.status_code == 409
    assert "different card" in response.json()["error"]["message"]

    paid = _transfer(deposit["amount"], message_id=2)
    assert paid.status == CardTransfer.Status.MATCHED
    stray = _transfer("5000", message_id=3)
    response = staff_client.post(
        f"{CARD_TRANSFERS}/{stray.id}/assign", {"deposit": deposit["id"]}, format="json"
    )
    assert response.status_code == 409
    assert WalletTransaction.objects.count() == 1


def test_transfer_cannot_pay_a_deposit_opened_after_it(customer_client, staff_client):
    early = _transfer("100000", received_at=timezone.now() - timedelta(hours=1))
    deposit = _start(customer_client).json()["deposit"]

    response = staff_client.post(
        f"{CARD_TRANSFERS}/{early.id}/assign", {"deposit": deposit["id"]}, format="json"
    )

    assert response.status_code == 409
    assert "before this deposit" in response.json()["error"]["message"]
    assert customer_client.get(WALLET).json()["balance"] == "0.00"


def test_card_transfers_are_staff_only(customer_client):
    assert customer_client.get(CARD_TRANSFERS).status_code == 403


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
        "methods": [  # CHECKOUT.UZ is not active in this test
            {
                "method": "humo",
                "kind": "transfer",
                "auto_confirm": True,
                "min_amount": "1000.00",
                "max_amount": "50000000.00",
            }
        ],
        "humo_card": None,  # auto-confirmed: each deposit gets its card and amount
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


BOT_ID = 777000123
ACCOUNT_ID = 555


def bot_message(id_, text, sender_id=BOT_ID):
    """An incoming message as Telethon gives it; by default sent by the HUMO bot."""
    return SimpleNamespace(
        id=id_, raw_text=text, date=timezone.now(), out=False, sender_id=sender_id
    )


def own_message(id_, text):
    """A message the listening account itself wrote in the bot chat."""
    return SimpleNamespace(
        id=id_, raw_text=text, date=timezone.now(), out=True, sender_id=ACCOUNT_ID
    )


@pytest.fixture
def listener(monkeypatch):
    async def record_inline(credit, **kwargs):  # same thread: in-memory SQLite
        return humo._record_sync(credit, **kwargs)

    monkeypatch.setattr(humo, "_record", record_inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    instance = object.__new__(humo.HumoListener)
    instance.cards = {"1234"}
    instance.bot_id = BOT_ID
    instance._failure = None
    return instance


def _amount_text(deposit) -> str:
    return f"{int(Decimal(deposit['amount'])):,}".replace(",", ".") + ",00"


def test_backfill_records_only_credits_to_our_cards(customer_client, listener):
    deposit = _start(customer_client).json()["deposit"]
    amount = _amount_text(deposit)
    messages = [  # newest first, as Telegram returns them
        bot_message(3, "Menu"),
        bot_message(2, humo_message(amount, last4="9999")),
        bot_message(1, humo_message(amount)),
    ]

    async def iter_messages(_bot, limit):
        for message in messages[:limit]:
            yield message

    listener.humo = SimpleNamespace(client=SimpleNamespace(iter_messages=iter_messages))

    assert asyncio.run(listener.backfill()) == 1
    assert asyncio.run(listener.backfill()) == 1  # replay is harmless
    assert CardTransfer.objects.count() == 1
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]


def test_backfill_ignores_notifications_the_account_wrote_itself(customer_client, listener, caplog):
    """Typing a fake "🎉 To'ldirish" to the bot must not credit a pending deposit."""
    deposit = _start(customer_client).json()["deposit"]
    fake = humo_message(_amount_text(deposit))
    messages = [
        own_message(3, "/start"),  # ordinary command: ignored quietly
        own_message(2, fake),
        bot_message(1, fake, sender_id=ACCOUNT_ID),  # incoming, but not from the bot
    ]

    async def iter_messages(_bot, limit):
        for message in messages[:limit]:
            yield message

    listener.humo = SimpleNamespace(client=SimpleNamespace(iter_messages=iter_messages))

    assert asyncio.run(listener.backfill()) == 0
    assert CardTransfer.objects.count() == 0
    assert Deposit.objects.get(pk=deposit["id"]).status == Deposit.Status.PENDING
    warnings = [r for r in caplog.records if "bot did not send" in r.getMessage()]
    assert sorted(r.message_id for r in warnings) == [1, 2]  # not the /start command
    assert customer_client.get(WALLET).json()["balance"] == "0.00"


def test_live_handler_credits_bot_messages_and_ignores_own_messages(customer_client, listener):
    deposit = _start(customer_client).json()["deposit"]
    text = humo_message(_amount_text(deposit))

    asyncio.run(listener._on_message(SimpleNamespace(message=own_message(11, text))))
    assert CardTransfer.objects.count() == 0
    assert customer_client.get(WALLET).json()["balance"] == "0.00"

    asyncio.run(listener._on_message(SimpleNamespace(message=bot_message(12, text))))
    assert CardTransfer.objects.get().status == CardTransfer.Status.MATCHED
    assert customer_client.get(WALLET).json()["balance"] == deposit["amount"]
    assert listener._failure is None


def test_is_from_bot():
    assert humo.is_from_bot(bot_message(1, "x"), BOT_ID)
    assert not humo.is_from_bot(own_message(1, "x"), BOT_ID)
    assert not humo.is_from_bot(bot_message(1, "x"), None)  # bot not resolved yet
    assert not humo.is_from_bot(bot_message(1, "x", sender_id=42), BOT_ID)


def test_listener_refuses_to_start_without_credentials(humo_settings):
    humo_settings.HUMO_TG_SESSION = ""

    with pytest.raises(humo.ListenerNotConfigured, match="HUMO_TG_SESSION"):
        humo.HumoListener()
