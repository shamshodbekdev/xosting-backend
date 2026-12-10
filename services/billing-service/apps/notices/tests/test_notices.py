"""Business notices (@Xosting_Notice_bot): events -> texts -> Telegram, once each."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import requests
from django.conf import settings
from django.utils import timezone

from apps.billing import services, wallet
from apps.billing.models import CardTransfer, Deposit, Plan
from apps.core.testing import event_types
from apps.notices import customers, render, stream, summary, tasks, telegram
from apps.notices.fmt import esc, money, when

pytestmark = pytest.mark.django_db(transaction=True)

TOKEN = "123456:SECRET-TOKEN"
RECEIPT = b"\x89PNG\r\n\x1a\n" + b"0" * 100


@pytest.fixture(autouse=True)
def eager_retries():
    """Let eager tasks run their retries inline (propagation would raise Retry instead)."""
    from config.celery import app

    previous = app.conf.task_eager_propagates
    app.conf.task_eager_propagates = False
    yield
    app.conf.task_eager_propagates = previous


@pytest.fixture(autouse=True)
def notice_env(settings, fake_redis, monkeypatch):
    settings.NOTICE_BOT_TOKEN = TOKEN
    settings.NOTICE_CHAT_IDS = ["111", "222"]
    settings.NOTICE_ADMIN_URL = "https://admin.xosting.net"
    for module in ("apps.notices.stream", "apps.notices.tasks", "apps.notices.ip_registry"):
        monkeypatch.setattr(f"{module}.get_redis", lambda: fake_redis)
    return settings


@pytest.fixture
def customer(monkeypatch, customer_id):
    person = customers.Customer(
        user_id=customer_id,
        email="vali@mail.uz",
        full_name="Vali <Karimov>",
        phone="+998901234567",
        email_verified=True,
    )
    monkeypatch.setattr(customers, "lookup", lambda user_id: person)
    return person


class FakeTelegram:
    """Stands in for requests.post to api.telegram.org."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.failures: list = []  # queued responses/exceptions, consumed first

    def __call__(self, url, json=None, timeout=None):
        assert TOKEN in url and json["parse_mode"] == "HTML"
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        self.sent.append((json["chat_id"], json["text"]))
        return Response(200, {"ok": True, "result": {}})


class Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def tg(monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr("apps.notices.telegram.requests.post", fake)
    return fake


def _evt(event_type, payload, user_id=None, **extra):
    return {
        "id": str(uuid.uuid4()),
        "type": event_type,
        "source": "test",
        "occurred_at": "2026-12-02T10:30:00.000+00:00",
        "user_id": user_id,
        "payload": payload,
        **extra,
    }


def _published(fake_redis, event_type):
    for _, fields in fake_redis.xrange(settings.EVENTS_STREAM):
        if fields[b"type"].decode() == event_type:
            evt = stream.decode(fields)
            return evt
    raise AssertionError(f"{event_type} not published")


def _manual_deposit(user_id, amount="250000"):
    return wallet.create_manual_deposit(
        user_id,
        amount=Decimal(amount),
        method="humo",
        receipt=RECEIPT,
        receipt_name="chek.png",
        receipt_content_type="image/png",
        payer_account="9860****1234",
        comment="<script>x</script>",
    )


# --------------------------------------------------------------------- format ---


def test_money_time_and_escaping():
    assert money("1234567.00") == "1 234 567 so'm"
    assert money(Decimal("1500.50")) == "1 500.50 so'm"
    assert money("10", "USD") == "10 USD"
    assert when("2026-12-02T19:30:00+00:00") == "03.12.2026 00:30"  # Tashkent is UTC+5
    assert esc("<b>&</b>") == "&lt;b&gt;&amp;&lt;/b&gt;"


def test_long_messages_are_split_into_valid_parts():
    body = esc("<tag> & " * 2000)  # ~18 000 chars of entities, one single line
    text = "🆘 <b>Yangi tiket</b>\n\n<blockquote>" + body + "</blockquote>\nend"
    parts = telegram.split_message(text)

    assert len(parts) > 1
    assert all(len(p) <= telegram.MAX_LENGTH for p in parts)
    for part in parts:
        assert part.count("<blockquote>") == part.count("</blockquote>")
        assert "&lt" not in part.replace("&lt;", "")  # no entity cut in half
    assert telegram.split_message("short") == ["short"]


def test_telegram_errors_are_classified_and_never_leak_the_token(monkeypatch):
    def post(status, body):
        monkeypatch.setattr(
            "apps.notices.telegram.requests.post", lambda *a, **k: Response(status, body)
        )

    post(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}})
    with pytest.raises(telegram.TransientError) as exc:
        telegram.send_message("1", "x")
    assert exc.value.retry_after == 7

    post(400, {"ok": False, "description": "Bad Request: chat not found"})
    with pytest.raises(telegram.PermanentError, match="chat not found"):
        telegram.send_message("1", "x")

    post(502, {})
    with pytest.raises(telegram.TransientError):
        telegram.send_message("1", "x")

    def boom(url, **kwargs):
        raise requests.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr("apps.notices.telegram.requests.post", boom)
    with pytest.raises(telegram.TransientError) as exc:
        telegram.send_message("1", "x")
    assert TOKEN not in str(exc.value) and exc.value.__cause__ is None


# ------------------------------------------------------------------ renderers ---


def test_registration_notice_escapes_user_input():
    text = render.render(
        _evt(
            "user.registered",
            {
                "email": "a@b.uz",
                "first_name": "<b>Ali</b>",
                "last_name": "&Co",
                "phone": "+998 90",
                "email_verified": False,
                "registered_at": "2026-12-02T10:30:00+00:00",
            },
        )
    )
    assert "&lt;b&gt;Ali&lt;/b&gt; &amp;Co" in text
    assert "<b>Ali</b>" not in text
    assert "02.12.2026 15:30" in text
    assert "Email tasdiqlangan: ❌ yo'q" in text
    assert 'href="https://admin.xosting.net/dashboard/customers"' in text


def test_receipt_waiting_then_approved_with_new_balance(fake_redis, customer, customer_id):
    deposit = _manual_deposit(customer_id)
    waiting = render.render(_published(fake_redis, "deposit.created"))
    assert "Yangi chek tasdiqlashni kutyapti" in waiting
    assert "250 000 so'm" in waiting and deposit.number in waiting
    assert "&lt;script&gt;" in waiting and "Vali &lt;Karimov&gt;" in waiting
    assert "KATTA" not in waiting

    wallet.approve_deposit(str(deposit.id), reviewer_id=str(uuid.uuid4()))
    approved = render.render(_published(fake_redis, "deposit.approved"))
    assert "Hisob to'ldirildi" in approved
    assert "Yangi balans: <b>250 000 so'm</b>" in approved
    assert "HUMO karta (chek bilan o'tkazma)" in approved
    assert "/dashboard/payments" in approved

    # an online deposit being created is not something staff act on
    online = _evt("deposit.created", {"deposit_id": str(deposit.id)})
    Deposit.objects.filter(pk=deposit.pk).update(channel=Deposit.Channel.ONLINE)
    assert render.render(online) is None


def test_large_deposits_are_flagged(fake_redis, customer, customer_id):
    small = _manual_deposit(customer_id, amount="1000000")
    large = _manual_deposit(customer_id, amount="1000001")
    assert "KATTA" not in render.deposit_created(_evt("x", {"deposit_id": str(small.id)}))
    text = render.deposit_created(_evt("x", {"deposit_id": str(large.id)}))
    assert text.startswith("💎 <b>KATTA TO'LOV</b>")
    wallet.approve_deposit(str(large.id), reviewer_id=str(uuid.uuid4()))
    assert "KATTA TO'LOV" in render.deposit_approved(_evt("x", {"deposit_id": str(large.id)}))


def test_rejected_failed_and_expired_deposits(fake_redis, customer, customer_id):
    rejected = _manual_deposit(customer_id)
    wallet.reject_deposit(str(rejected.id), reviewer_id=str(uuid.uuid4()), reason="Chek <soxta>")
    text = render.render(_published(fake_redis, "deposit.rejected"))
    assert "To'lov rad etildi" in text and "Chek &lt;soxta&gt;" in text

    online = Deposit.objects.create(
        number="DEP-T-1",
        user_id=customer_id,
        amount=Decimal("50000"),
        method="checkout",
        channel=Deposit.Channel.ONLINE,
    )
    wallet.abandon_online_deposit(str(online.id))
    text = render.render(_published(fake_redis, "deposit.failed"))
    assert "To'lov amalga oshmadi" in text and "to'lovni ochib bera olmadi" in text

    Deposit.objects.create(
        number="DEP-T-2",
        user_id=customer_id,
        amount=Decimal("100345"),
        method="humo",
        channel=Deposit.Channel.AUTO,
        destination="9860123456781234",
        expires_at=timezone.now() - timedelta(hours=2),
    )
    assert wallet.expire_card_transfer_deposits() == 1
    text = render.render(_published(fake_redis, "deposit.expired"))
    assert "HUMO to'lov muddati o'tdi" in text and "100 345 so'm" in text


def test_unmatched_humo_transfer(fake_redis):
    transfer = wallet.record_card_transfer(
        source=CardTransfer.Source.HUMO,
        message_id=77,
        amount=Decimal("123456"),
        currency="UZS",
        card_last4="1234",
        received_at=timezone.now(),
    )
    assert transfer.status == CardTransfer.Status.UNMATCHED
    text = render.render(_published(fake_redis, "card_transfer.unmatched"))
    assert "mos kelmadi" in text and "123 456 so'm" in text and "*1234" in text


def test_ticket_notices_carry_full_escaped_text(customer, customer_id):
    body = "Sayt <ishlamayapti> & DB xato\n" + "x" * 300
    created = render.render(
        _evt(
            "support.ticket.created",
            {
                "ticket_id": "ab12cd34-0000-0000-0000-000000000000",
                "number": "AB12CD34",
                "subject": "Sayt <down>",
                "department": "technical",
                "priority": "urgent",
                "body": body,
            },
            user_id=customer_id,
        )
    )
    assert "#AB12CD34" in created and "Sayt &lt;down&gt;" in created
    assert "Texnik" in created and "🔴 shoshilinch" in created
    assert esc(body) in created  # the full text, not a preview
    assert "vali@mail.uz" in created and "+998901234567" in created

    reply = render.render(
        _evt(
            "support.ticket.customer_replied",
            {"number": "AB12CD34", "subject": "Sayt", "body": "Rahmat <3"},
            user_id=customer_id,
        )
    )
    assert "Mijoz tiketga javob yozdi" in reply and "Rahmat &lt;3" in reply


def test_nothing_about_test_accounts_is_announced(fake_redis, monkeypatch, customer_id):
    """Accounts on example.com are the automated tests': no notice of any kind."""
    bot = customers.Customer(
        user_id=customer_id, email="e2e-ui-1796838985@Example.com", full_name="Aziz Karimovich"
    )
    monkeypatch.setattr(customers, "lookup", lambda user_id: bot)

    for kind in ("support.ticket.created", "support.ticket.customer_replied"):
        payload = {"number": "8D39FF00", "subject": "Pochta sozlamalari", "body": "?"}
        assert render.render(_evt(kind, payload, user_id=customer_id)) is None

    deposit = _manual_deposit(customer_id)
    assert render.render(_published(fake_redis, "deposit.created")) is None
    wallet.approve_deposit(str(deposit.id), reviewer_id=str(uuid.uuid4()))
    assert render.render(_published(fake_redis, "deposit.approved")) is None

    plan = Plan.objects.create(
        code="hosting-e2e",
        name="E2E",
        service_type="hosting",
        price=Decimal("12000"),
        period_months=1,
    )
    services.subscribe(customer_id, plan, resource_ref="e2e.uz")
    assert render.render(_published(fake_redis, "subscription.created")) is None
    overdue = {"invoice_id": str(uuid.uuid4()), "number": "X", "total": "1", "currency": "UZS"}
    assert render.render(_evt("invoice.overdue", overdue, user_id=customer_id)) is None

    email = "e2e-admin-cust-1796838985@example.com"
    assert render.render(_evt("user.registered", {"email": email, "first_name": "E2E"})) is None
    staff = {"email": "e2e-admin-staff-1@example.com", "role": "admin", "ip": "203.0.113.9"}
    assert render.render(_evt("staff.logged_in", staff, user_id="s1")) is None
    assert render.render(_evt("staff.created", {**staff, "actor_email": "a@x.uz"})) is None


def test_real_customers_are_still_announced(customer, customer_id):
    payload = {"number": "8D39FF00", "subject": "Pochta", "body": "?"}
    assert render.render(_evt("support.ticket.created", payload, user_id=customer_id))
    reg = {"email": "ali@example.com.uz", "first_name": "Ali"}  # only the exact domain is skipped
    assert render.render(_evt("user.registered", reg)) is not None


def test_trial_notices(fake_redis, customer, customer_id):
    plan = Plan.objects.create(
        code="hosting-start",
        name="Start",
        service_type="hosting",
        price=Decimal("12000"),
        period_months=1,
    )
    sub = services.grant_trial(customer_id, plan, hours=24, resource_ref="xs.xosting.net")
    text = render.render(_published(fake_redis, "subscription.activated"))
    assert "Bepul sinov faollashtirildi" in text and "gacha" in text

    services.end_trials(sub.current_period_end + timedelta(seconds=1))
    text = render.render(_published(fake_redis, "subscription.suspended"))
    assert "Bepul sinov muddati tugadi" in text and "to'lov qilinmagani" not in text


def test_order_lifecycle_notices(fake_redis, customer, customer_id):
    plan = Plan.objects.create(
        code="hosting-pro",
        name="Pro <hosting>",
        service_type="hosting",
        price=Decimal("49000"),
        period_months=1,
    )
    sub, invoice = services.subscribe(customer_id, plan, resource_ref="example.uz")
    text = render.render(_published(fake_redis, "subscription.created"))
    assert "Yangi buyurtma" in text and "Pro &lt;hosting&gt;" in text
    assert "example.uz" in text and "49 000 so'm" in text and invoice.number in text

    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key="k1"
    )
    text = render.render(_published(fake_redis, "subscription.activated"))
    assert "Buyurtma faollashtirildi" in text and "gacha" in text

    changed = render.render(
        _evt(
            "subscription.plan_changed",
            {"subscription_id": str(sub.id), "old_plan_code": "start", "new_plan_code": "pro"},
            user_id=customer_id,
        )
    )
    assert "Tarif o'zgartirildi" in changed and "start" in changed

    suspended = render.render(
        _evt("subscription.suspended", {"subscription_id": str(sub.id)}, user_id=customer_id)
    )
    assert "to'lov qilinmagani uchun to'xtatildi" in suspended

    services.cancel_subscription(str(sub.id))
    text = render.render(_published(fake_redis, "subscription.cancelled"))
    assert "Buyurtma bekor qilindi" in text and "muddat tugaguncha" in text

    overdue = render.render(
        _evt(
            "invoice.overdue",
            {
                "invoice_id": str(invoice.id),
                "number": invoice.number,
                "total": "49000.00",
                "currency": "UZS",
                "due_at": "2026-12-01T00:00:00+00:00",
            },
            user_id=customer_id,
        )
    )
    assert "Hisob-faktura muddati o'tdi" in overdue and "/dashboard/invoices" in overdue


def test_admin_login_notice_only_for_new_ips():
    def login(ip, user="u1"):
        payload = {"email": "a@x.uz", "role": "admin", "ip": ip, "user_agent": "<UA>"}
        return render.render(_evt("staff.logged_in", payload, user_id=user))

    first = login("203.0.113.7")
    assert "yangi IP" in first and "203.0.113.7" in first and "&lt;UA&gt;" in first
    assert login("203.0.113.7") is None
    assert login("198.51.100.1") is not None
    assert login("203.0.113.7", user="u2") is not None  # per person
    assert login("") is None


def test_new_admin_notice():
    text = render.render(
        _evt(
            "staff.created",
            {"email": "new@x.uz", "full_name": "Aziz", "role": "admin", "actor_email": "b@x.uz"},
        )
    )
    assert "Yangi administrator yaratildi" in text and "b@x.uz" in text


def test_unknown_customer_is_shown_not_failed(monkeypatch, customer_id):
    monkeypatch.setattr(
        customers, "lookup", lambda uid: customers.Customer(user_id=uid, found=False)
    )
    text = render.render(
        _evt("support.ticket.customer_replied", {"body": "hi"}, user_id=customer_id)
    )
    assert "topilmadi" in text


# ------------------------------------------------------------ pump & delivery ---


def test_pump_reads_only_new_events_and_acks_everything(fake_redis):
    fake_redis.xadd(settings.EVENTS_STREAM, {"id": "old", "type": "user.registered"})
    assert tasks.pump_events() == 0  # creates the group at "$": history is not replayed

    def add(event_type, event_id):
        fake_redis.xadd(
            settings.EVENTS_STREAM,
            {"id": event_id, "type": event_type, "payload": json.dumps({"email": "a@b"})},
        )

    add("user.registered", "e1")
    add("invoice.created", "e2")  # not a business notice
    add("user.registered", "e3")
    queued = []
    assert stream.pump(queued.append) == 2
    assert [e["id"] for e in queued] == ["e1", "e3"]
    pending = fake_redis.xpending(settings.EVENTS_STREAM, settings.NOTICE_CONSUMER_GROUP)
    assert pending["pending"] == 0


def test_pump_keeps_entries_when_queueing_fails(fake_redis):
    stream.pump(lambda e: None)
    fake_redis.xadd(settings.EVENTS_STREAM, {"id": "e1", "type": "user.registered"})

    def broker_down(evt):
        raise ConnectionError("broker down")

    with pytest.raises(ConnectionError):
        stream.pump(broker_down)
    queued = []
    assert stream.pump(queued.append) == 1  # re-read from the pending list
    assert queued[0]["id"] == "e1"
    assert fake_redis.get(stream.LOCK_KEY) is None


def test_pump_is_off_without_a_token(settings, fake_redis):
    settings.NOTICE_BOT_TOKEN = ""
    assert tasks.pump_events() == 0
    assert fake_redis.exists(settings.EVENTS_STREAM) == 0  # no group, no stream created


def test_event_reaches_both_chats_exactly_once(tg):
    evt = _evt("user.registered", {"email": "a@b.uz", "first_name": "Ali"})
    tasks.deliver_event.delay(evt)
    tasks.deliver_event.delay(evt)  # stream redelivery / duplicate event

    assert sorted(chat for chat, _ in tg.sent) == ["111", "222"]
    assert all("Yangi ro'yxatdan o'tish" in text for _, text in tg.sent)


def test_long_notice_is_sent_in_parts(tg, customer, customer_id):
    tasks.deliver_event.delay(
        _evt(
            "support.ticket.created",
            {"number": "X1", "subject": "s", "body": "a" * 9000},
            user_id=customer_id,
        )
    )
    to_first = [text for chat, text in tg.sent if chat == "111"]
    assert len(to_first) == 3
    assert all(len(t) <= telegram.MAX_LENGTH for t in to_first)


def test_telegram_outage_is_retried_without_duplicates(tg, monkeypatch):
    tg.failures = [Response(502, {}), Response(429, {"parameters": {"retry_after": 1}})]
    retries = []
    original = tasks.send_notice.retry

    def retry(*args, **kwargs):
        retries.append(kwargs.get("countdown"))
        return original(*args, **kwargs)

    monkeypatch.setattr(tasks.send_notice, "retry", retry)
    tasks.deliver_event.delay(_evt("user.registered", {"email": "a@b.uz"}))

    assert retries == [10, 1]
    assert sorted(chat for chat, _ in tg.sent) == ["111", "222"]


def test_permanent_telegram_error_is_not_retried(tg, caplog):
    tg.failures = [Response(400, {"ok": False, "description": "Bad Request: chat not found"})]
    tasks.deliver_event.delay(_evt("user.registered", {"email": "a@b.uz"}))
    assert [chat for chat, _ in tg.sent] == ["222"]
    assert "notice rejected by Telegram" in caplog.text


def test_lookup_failure_retries_the_render(tg, monkeypatch, customer_id):
    calls = []

    def flaky(user_id):
        calls.append(user_id)
        if len(calls) == 1:
            raise customers.LookupFailed("auth down")
        return customers.Customer(user_id=user_id, full_name="Ali")

    monkeypatch.setattr(customers, "lookup", flaky)
    tasks.deliver_event.delay(
        _evt("support.ticket.customer_replied", {"body": "hi"}, user_id=customer_id)
    )
    assert len(calls) == 2 and len(tg.sent) == 2


def test_user_requests_never_wait_for_telegram(customer_client, fake_redis, monkeypatch):
    def unreachable(*args, **kwargs):
        raise AssertionError("Telegram must not be called in the request")

    monkeypatch.setattr("apps.notices.telegram.requests.post", unreachable)
    response = customer_client.post(
        "/api/v1/billing/deposits",
        {
            "amount": "50000",
            "method": "humo",
            "receipt": __import__("io").BytesIO(RECEIPT),
        },
        format="multipart",
    )
    assert response.status_code in (201, 400), response.content
    if response.status_code == 201:
        assert "deposit.created" in event_types(fake_redis)


# -------------------------------------------------------------- daily summary ---


def test_daily_summary(tg, monkeypatch, customer_id, plan):
    yesterday = date(2026, 12, 1)
    start, _ = summary.window(yesterday)
    deposit = _manual_deposit(customer_id, amount="300000")
    wallet.approve_deposit(str(deposit.id), reviewer_id=str(uuid.uuid4()))
    Deposit.objects.filter(pk=deposit.pk).update(reviewed_at=start + timedelta(hours=10))
    sub, _ = services.subscribe(customer_id, plan)
    type(sub).objects.filter(pk=sub.pk).update(created_at=start + timedelta(hours=1))
    _manual_deposit(customer_id)  # still waiting

    def internal(base_url, path, params=None):
        if "auth" in base_url:
            assert params["since"].startswith("2026-12-01T00:00:00+05:00")
            return {"registrations": 4, "registrations_verified": 3, "customers_total": 120}
        return None  # support-service down: shown as "—", summary still sent

    monkeypatch.setattr(summary, "_internal", internal)
    assert tasks.daily_summary.delay("2026-12-01").get() is True

    text = tg.sent[0][1]
    assert "Kunlik hisobot — 01.12.2026" in text and "Seshanba" in text
    assert "Yangi ro'yxatdan o'tganlar: <b>4</b>" in text
    assert "Hisob to'ldirishlar: <b>300 000 so'm</b> (1 ta)" in text
    assert "Yangi: <b>1</b>" in text
    assert "Ochiq tiketlar: <b>—</b>" in text
    assert "Tasdiq kutayotgan cheklar: 1" in text
    tasks.daily_summary.delay("2026-12-01")
    assert len(tg.sent) == 2  # once per chat, even if the task runs again
