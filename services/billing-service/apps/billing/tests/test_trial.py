"""Free trials granted by staff: no invoice while trying, suspended at the end."""

import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.conf import settings as django_settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.billing import services
from apps.billing.models import Invoice, Plan, Subscription

from .conftest import event_types

pytestmark = pytest.mark.django_db(transaction=True)


def _events(redis_client, etype):
    return [
        json.loads(fields[b"payload"])
        for _, fields in redis_client.xrange(django_settings.EVENTS_STREAM)
        if fields[b"type"].decode() == etype
    ]


@pytest.fixture
def trial(plan, customer_id):
    return services.grant_trial(customer_id, plan, hours=24, resource_ref="xs.xosting.net")


def test_trial_is_active_for_the_hours_given_without_an_invoice(trial, fake_redis):
    assert trial.status == Subscription.Status.ACTIVE
    assert trial.is_trial
    assert trial.current_period_end - trial.current_period_start == timedelta(hours=24)
    assert not Invoice.objects.exists()
    types = event_types(fake_redis)
    assert "subscription.activated" in types and "subscription.trial_started" in types
    assert "invoice.created" not in types
    activated = _events(fake_redis, "subscription.activated")[0]
    assert activated["service_type"] == "hosting"
    assert activated["resource_ref"] == "xs.xosting.net"


def test_no_renewal_invoice_before_the_trial_ends(trial):
    assert services.generate_renewal_invoices(trial.current_period_end - timedelta(hours=1)) == 0


def test_trial_is_suspended_at_its_end_with_one_invoice(trial, fake_redis):
    assert services.end_trials(trial.current_period_end - timedelta(minutes=1)) == 0
    end = trial.current_period_end + timedelta(seconds=30)
    assert services.end_trials(end) == 1
    assert services.end_trials(end + timedelta(minutes=5)) == 0  # idempotent

    trial.refresh_from_db()
    assert trial.status == Subscription.Status.SUSPENDED
    invoice = Invoice.objects.get()
    assert invoice.status == Invoice.Status.OPEN
    assert invoice.total == Decimal("29000.00")
    assert invoice.period_start is None
    suspended = _events(fake_redis, "subscription.suspended")
    assert len(suspended) == 1
    assert suspended[0]["reason"] == "trial_ended"
    assert suspended[0]["number"] == invoice.number
    assert suspended[0]["plan_name"] == "Start"
    # the regular overdue run does not suspend it again or mark it past due
    services.process_overdue_invoices(invoice.due_at + timedelta(days=30))
    trial.refresh_from_db()
    assert trial.status == Subscription.Status.SUSPENDED
    assert len(_events(fake_redis, "subscription.suspended")) == 1


def test_paying_after_the_trial_restores_it_for_a_full_period(trial, fake_redis):
    services.end_trials(trial.current_period_end + timedelta(seconds=1))
    invoice = Invoice.objects.get()
    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key="trial-pay"
    )
    trial.refresh_from_db()
    assert trial.status == Subscription.Status.ACTIVE
    assert not trial.is_trial
    assert trial.current_period_end > timezone.now() + timedelta(days=27)
    assert "subscription.reactivated" in event_types(fake_redis)
    # from now on it renews like any paid subscription
    assert services.end_trials(trial.current_period_end + timedelta(days=1)) == 0


def test_paying_during_the_trial_is_not_possible_without_an_invoice(trial):
    # the customer simply waits for the end or orders a plan; nothing is billed early
    assert not Invoice.objects.filter(subscription=trial).exists()


def test_trial_limits(plan, customer_id):
    with pytest.raises(services.BillingError):
        services.grant_trial(customer_id, plan, hours=0)
    with pytest.raises(services.BillingError):
        services.grant_trial(customer_id, plan, hours=24 * 31)
    domain_plan = Plan.objects.create(
        code="domain-registration",
        name="Domain registration",
        service_type="domain",
        price=Decimal("45000.00"),
        period_months=12,
    )
    with pytest.raises(services.BillingError):
        services.grant_trial(customer_id, domain_plan, hours=24)
    services.grant_trial(customer_id, plan, hours=24)
    with pytest.raises(services.BillingError):  # one trial per customer
        services.grant_trial(customer_id, plan, hours=24)


def test_grant_trial_command_accepts_the_client_code(plan, customer_id, fake_redis, capsys):
    code = "XN-" + customer_id.replace("-", "")[:6].upper()
    call_command(
        "grant_trial",
        code,
        "--plan",
        "hosting-start",
        "--hours",
        "24",
        "--user-id",
        customer_id,
    )
    sub = Subscription.objects.get(user_id=customer_id)
    assert sub.is_trial and sub.resource_ref == "xs.xosting.net"
    assert "trial" in capsys.readouterr().out
    with pytest.raises(CommandError):  # the code must match the user id
        call_command("grant_trial", "XN-000000", "--user-id", customer_id)
