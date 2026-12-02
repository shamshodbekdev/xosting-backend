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
