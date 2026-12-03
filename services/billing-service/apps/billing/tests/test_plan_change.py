"""Plan upgrades/downgrades (proration) and ending a subscription whose hosting is gone."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
import requests
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.utils import timezone

from apps.billing import hosting_events, plan_change, services, wallet
from apps.billing.models import Invoice, Plan, Subscription, WalletTransaction

from .conftest import event_types

pytestmark = pytest.mark.django_db(transaction=True)


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {"fits": True, "problems": []}

    def json(self):
        return self._body


@pytest.fixture
def hosting(monkeypatch):
    """hosting-service's fit check: set .response (or .error) per test."""

    class Hosting:
        response = FakeResponse()
        error = None
        calls: list[dict] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        Hosting.calls.append({"url": url, "params": params, "headers": headers})
        if Hosting.error:
            raise Hosting.error
        return Hosting.response

    Hosting.calls = []
    monkeypatch.setattr(plan_change.requests, "get", fake_get)
    return Hosting


@pytest.fixture
def plans(plan):
    business = Plan.objects.create(
        code="hosting-business",
        name="Business",
        service_type="hosting",
        price=Decimal("59000.00"),
        period_months=1,
    )
    return {"start": plan, "business": business}


def active(customer_id, plan, *, days_left=15):
    subscription, invoice = services.subscribe(customer_id, plan)
    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key=f"init-{plan.pk}"
    )
    subscription.refresh_from_db()
    # put "now" in the middle of a 30-day period
    end = timezone.now() + timedelta(days=days_left)
    Subscription.objects.filter(pk=subscription.pk).update(
        current_period_end=end, current_period_start=end - timedelta(days=30)
    )
    subscription.refresh_from_db()
    return subscription


URL = "/api/v1/billing/subscriptions/{}/change-plan"


def test_quote_is_prorated_over_the_days_left(plans, customer_id, hosting, customer_client):
    sub = active(customer_id, plans["start"])
    quote = customer_client.get(URL.format(sub.id), {"plan_code": "hosting-business"}).json()[
        "quote"
    ]
    assert quote["direction"] == "upgrade"
    assert quote["days_left"] == 15
    # (59000 - 29000) * ~15/30 (a month is 30-31 days): about half the difference
    assert 14000 <= Decimal(quote["amount"]) <= 15100
    assert quote["fits"] is True
    assert hosting.calls[0]["params"] == {"plan_code": "hosting-business"}
    assert hosting.calls[0]["headers"]["X-Internal-Token"] == settings.INTERNAL_API_TOKEN
    assert hosting.calls[0]["url"].endswith(f"/internal/v1/hosting/subscriptions/{sub.id}/plan-fit")
    # a preview changes nothing
    assert not Invoice.objects.filter(kind=Invoice.Kind.CHANGE).exists()


def test_upgrade_issues_an_invoice_and_switches_when_paid(
    plans, customer_id, hosting, customer_client, fake_redis
):
    sub = active(customer_id, plans["start"])
    services.generate_renewal_invoices(sub.current_period_end - timedelta(days=1))
    renewal = Invoice.objects.get(kind=Invoice.Kind.RENEWAL)

    body = customer_client.post(URL.format(sub.id), {"plan_code": "hosting-business"}).json()
    invoice = Invoice.objects.get(pk=body["invoice"]["id"])
    assert invoice.kind == Invoice.Kind.CHANGE and invoice.total == Decimal(body["quote"]["amount"])
    assert body["subscription"]["plan"]["code"] == "hosting-start"  # not yet
    assert body["subscription"]["pending_plan"] == "hosting-business"

    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key="up"
    )
    sub.refresh_from_db()
    assert sub.plan.code == "hosting-business" and sub.pending_plan is None
    assert sub.status == Subscription.Status.ACTIVE
    renewal.refresh_from_db()
    assert renewal.status == Invoice.Status.VOID  # re-issued at the new price later
    assert "subscription.plan_changed" in event_types(fake_redis)
    changed = [
        json.loads(f[b"payload"])
        for _, f in fake_redis.xrange(settings.EVENTS_STREAM)
        if f[b"type"] == b"subscription.plan_changed"
    ][0]
    assert changed["plan_code"] == "hosting-business" and changed["service_type"] == "hosting"
    services.generate_renewal_invoices(sub.current_period_end - timedelta(days=1))
    new_renewal = Invoice.objects.get(kind=Invoice.Kind.RENEWAL, status=Invoice.Status.OPEN)
    assert new_renewal.total == Decimal("59000.00")


def test_downgrade_switches_now_and_credits_the_difference(
    plans, customer_id, hosting, customer_client
):
    sub = active(customer_id, plans["business"])
    body = customer_client.post(URL.format(sub.id), {"plan_code": "hosting-start"}).json()
    assert body["invoice"] is None
    assert body["quote"]["direction"] == "downgrade"
    credit = -Decimal(body["quote"]["amount"])
    assert credit > 0
    sub.refresh_from_db()
    assert sub.plan.code == "hosting-start"
    assert wallet.get_wallet(customer_id).balance == credit
    assert WalletTransaction.objects.get(kind=WalletTransaction.Kind.CREDIT).amount == credit


def test_downgrade_over_the_new_limits_is_refused(plans, customer_id, hosting, customer_client):
    sub = active(customer_id, plans["business"])
    problems = [{"resource": "sites", "used": 3, "limit": 1}]
    hosting.response = FakeResponse(body={"fits": False, "problems": problems})

    preview = customer_client.get(URL.format(sub.id), {"plan_code": "hosting-start"}).json()
    assert preview["quote"]["fits"] is False and preview["quote"]["problems"] == problems

    response = customer_client.post(URL.format(sub.id), {"plan_code": "hosting-start"})
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "plan_does_not_fit"
    assert error["details"]["problems"] == problems
    sub.refresh_from_db()
    assert sub.plan.code == "hosting-business"
    assert wallet.get_wallet(customer_id).balance == 0


def test_change_is_refused_when_hosting_cannot_be_checked(
    plans, customer_id, hosting, customer_client
):
    sub = active(customer_id, plans["business"])
    hosting.error = requests.ConnectionError("down")
    assert (
        customer_client.post(URL.format(sub.id), {"plan_code": "hosting-start"}).status_code == 409
    )
    hosting.error = None
    hosting.response = FakeResponse(status_code=502, body={})
    assert (
        customer_client.post(URL.format(sub.id), {"plan_code": "hosting-start"}).status_code == 409
    )
    sub.refresh_from_db()
    assert sub.plan.code == "hosting-business"


def test_invalid_changes(plans, customer_id, hosting, customer_client, staff_client):
    sub = active(customer_id, plans["start"])
    url = URL.format(sub.id)
    assert customer_client.post(url, {"plan_code": "hosting-start"}).status_code == 409  # same
    assert customer_client.post(url, {"plan_code": "nope"}).status_code == 400
    plans["business"].is_active = False
    plans["business"].save()
    assert customer_client.post(url, {"plan_code": "hosting-business"}).status_code == 409
    # someone else's subscription does not exist for them
    from rest_framework.test import APIClient

    from apps.core.testing import make_token

    stranger = APIClient()
    stranger.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(str(uuid.uuid4()))}")
    assert stranger.post(url, {"plan_code": "hosting-start"}).status_code == 404
    # cancelled subscriptions cannot change
    services.cancel_subscription(str(sub.id))
    plans["business"].is_active = True
    plans["business"].save()
    assert customer_client.post(url, {"plan_code": "hosting-business"}).status_code == 409


def test_unpaid_upgrade_expires_without_making_the_subscription_past_due(
    plans, customer_id, hosting, customer_client
):
    sub = active(customer_id, plans["start"])
    customer_client.post(URL.format(sub.id), {"plan_code": "hosting-business"})
    later = timezone.now() + timedelta(days=settings.BILLING_INVOICE_DUE_DAYS + 1)
    services.process_overdue_invoices(later)
    sub.refresh_from_db()
    assert sub.status == Subscription.Status.ACTIVE
    assert plan_change.expire_unpaid_changes(later) == 1
    sub.refresh_from_db()
    assert sub.pending_plan is None and sub.plan.code == "hosting-start"
    assert Invoice.objects.get(kind=Invoice.Kind.CHANGE).status == Invoice.Status.VOID


def test_change_invoice_paid_after_the_subscription_ended_is_refunded(
    plans, customer_id, hosting, customer_client
):
    sub = active(customer_id, plans["start"])
    body = customer_client.post(URL.format(sub.id), {"plan_code": "hosting-business"}).json()
    invoice = Invoice.objects.get(pk=body["invoice"]["id"])
    Subscription.objects.filter(pk=sub.pk).update(status=Subscription.Status.SUSPENDED)
    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key="x"
    )
    sub.refresh_from_db()
    assert sub.plan.code == "hosting-start"
    assert wallet.get_wallet(customer_id).balance == invoice.total


def test_terminated_hosting_ends_the_subscription(plans, customer_id, fake_redis, monkeypatch):
    monkeypatch.setattr(hosting_events, "get_redis", lambda: fake_redis)
    sub = active(customer_id, plans["start"])
    services.generate_renewal_invoices(sub.current_period_end - timedelta(days=1))
    hosting_events.pump()  # creates the consumer group: only later events count

    fake_redis.xadd(
        settings.EVENTS_STREAM,
        {
            "id": str(uuid.uuid4()),
            "type": "hosting.account.terminated",
            "source": "hosting-service",
            "user_id": customer_id,
            "payload": json.dumps({"account_id": "a", "subscription_id": str(sub.id)}),
        },
    )
    assert hosting_events.pump() == 1
    sub.refresh_from_db()
    assert sub.status == Subscription.Status.CANCELLED and sub.auto_renew is False
    assert not Invoice.objects.filter(status__in=Invoice.PAYABLE_STATUSES).exists()
    # never billed again
    assert services.generate_renewal_invoices(sub.current_period_end - timedelta(days=1)) == 0
    assert hosting_events.pump() == 0  # acknowledged
    services.end_subscription(str(sub.id), reason="again")  # idempotent


def test_order_for_the_next_free_address_learns_its_address(
    plans, customer_id, fake_redis, monkeypatch
):
    monkeypatch.setattr(hosting_events, "get_redis", lambda: fake_redis)
    sub = active(customer_id, plans["start"])
    Subscription.objects.filter(pk=sub.pk).update(resource_ref="xs.xosting.net")
    other = active(customer_id, plans["business"])  # an own domain keeps its name
    hosting_events.pump()

    for subscription in (sub, other):
        fake_redis.xadd(
            settings.EVENTS_STREAM,
            {
                "id": str(uuid.uuid4()),
                "type": "hosting.account.provisioned",
                "source": "hosting-service",
                "user_id": customer_id,
                "payload": json.dumps(
                    {"subscription_id": str(subscription.id), "domain": "xs7.xosting.net"}
                ),
            },
        )
    assert hosting_events.pump() == 2
    sub.refresh_from_db()
    other.refresh_from_db()
    assert sub.resource_ref == "xs7.xosting.net"
    assert other.resource_ref != "xs7.xosting.net"


def test_quote_counts_whole_days(plans, customer_id, hosting):
    """Right after a renewal the whole difference is due, not a few so'm less every minute."""
    sub = active(customer_id, plans["start"])
    now = timezone.now()
    end = now + relativedelta(months=1) - timedelta(minutes=5)
    Subscription.objects.filter(pk=sub.pk).update(current_period_end=end)
    sub.refresh_from_db()

    q = plan_change.quote(sub, plans["business"], now=now)

    assert q.amount == plans["business"].price_for(1) - plans["start"].price_for(1)
    assert q.days_left == (end - (end - relativedelta(months=1))).days
