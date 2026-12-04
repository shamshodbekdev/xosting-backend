"""A domain is invoiced at its TLD's price, the price domain-service quotes."""

from decimal import Decimal

import pytest
from django.test import override_settings

from apps.billing.models import Invoice, Plan

pytestmark = pytest.mark.django_db(transaction=True)

PRICES = {"uz": Decimal("60000"), "com": Decimal("165000"), "io": Decimal("520000")}


@pytest.fixture
def domain_plan(db):
    return Plan.objects.create(
        code="domain-registration",
        name="Domain registration",
        service_type="domain",
        price=Decimal("45000"),
        period_months=12,
    )


def _order(client, name):
    return client.post(
        "/api/v1/billing/subscriptions",
        {"plan_code": "domain-registration", "resource_ref": name},
        format="json",
    )


@override_settings(DOMAIN_TLD_PRICES=PRICES)
@pytest.mark.parametrize(("name", "total"), [("shop.uz", "60000.00"), ("Shop.IO", "520000.00")])
def test_domain_is_invoiced_by_its_tld(customer_client, domain_plan, name, total):
    response = _order(customer_client, name)

    assert response.status_code == 201, response.content
    assert response.json()["invoice"]["total"] == total
    assert response.json()["subscription"]["amount"] == total
    assert Invoice.objects.get().lines.get().unit_price == Decimal(total)


@override_settings(DOMAIN_TLD_PRICES=PRICES)
@pytest.mark.parametrize("name", ["shop.xyz", ""])
def test_unsold_tld_or_missing_name_is_refused(customer_client, domain_plan, name):
    response = _order(customer_client, name)

    assert response.status_code in (400, 409), response.content
    assert not Invoice.objects.exists()


@override_settings(DOMAIN_TLD_PRICES=PRICES)
def test_hosting_price_is_unchanged_by_a_domain_resource(customer_client, plan):
    response = customer_client.post(
        "/api/v1/billing/subscriptions",
        {"plan_code": "hosting-start", "resource_ref": "shop.io"},
        format="json",
    )

    assert response.json()["invoice"]["total"] == "29000.00"


PUBLISHED = {
    "updated_at": "2026-12-04T12:00:00+00:00",
    "currency": "UZS",
    "tlds": {
        "com": {"register": "138000", "renew": "152000", "transfer": "145000"},
        "co.uk": {"register": "90000", "renew": "95000", "transfer": None},
        "uz": {"register": "60000", "renew": "60000", "transfer": "60000"},
    },
}


@pytest.fixture
def published(fake_redis):
    import json

    from apps.billing.models import DOMAIN_PRICES_KEY

    fake_redis.set(DOMAIN_PRICES_KEY, json.dumps(PUBLISHED))
    return PUBLISHED


def test_published_prices_win_and_depend_on_the_operation(published):
    from apps.billing.models import domain_price

    assert domain_price("Shop.COM") == Decimal("138000")
    assert domain_price("shop.com", "renew") == Decimal("152000")
    assert domain_price("shop.com", "transfer") == Decimal("145000")
    assert domain_price("shop.co.uk") == Decimal("90000")  # longest zone wins
    with pytest.raises(ValueError):
        domain_price("shop.co.uk", "transfer")
    with pytest.raises(ValueError):
        domain_price("shop.io")  # on the static list, not on sale any more
    with pytest.raises(ValueError):
        domain_price("my.shop.com")  # subdomains are not domains


def test_transfer_and_renewal_plans_use_their_price(published, customer_client, domain_plan):
    transfer = Plan.objects.create(
        code="domain-transfer",
        name="Domain transfer",
        service_type="domain",
        price=Decimal("45000"),
        period_months=12,
    )
    assert transfer.price_for(12, "shop.com") == Decimal("145000.00")
    response = _order(customer_client, "shop.com")
    assert response.json()["invoice"]["total"] == "138000.00"

    from datetime import timedelta

    from apps.billing import services
    from apps.billing.models import Subscription

    sub = Subscription.objects.get()
    invoice = Invoice.objects.get()
    services.record_payment(
        str(invoice.id), amount=invoice.total, provider="manual", idempotency_key="d1"
    )
    sub.refresh_from_db()
    services.generate_renewal_invoices(sub.current_period_end - timedelta(days=1))
    renewal = Invoice.objects.get(kind=Invoice.Kind.RENEWAL)
    assert renewal.total == Decimal("152000.00")


def test_subdomain_of_our_zone_is_refused(published, customer_client, domain_plan):
    response = _order(customer_client, "tessstt.xosting.net")
    assert response.status_code in (400, 409)
