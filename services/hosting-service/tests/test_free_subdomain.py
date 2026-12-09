"""Free <name>.xosting.net addresses and the one-click panel login."""

import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

from app.consumer import BillingEventConsumer, PermanentError
from app.subdomains import is_free_address, label_problem, slugify

from .conftest import make_token
from .test_consumer import activated

URL = "/api/v1/hosting/accounts"


def _create(client, staff_headers, customer_id, domain):
    return client.post(
        URL,
        json={"user_id": customer_id, "plan_code": "hosting-start", "domain": domain},
        headers=staff_headers,
    )


def _site_call(ispmanager):
    return next(c for c in ispmanager.calls if c["func"] == "webdomain.edit")


# ---------------------------------------------------------------- rules
@pytest.mark.parametrize(
    ("label", "problem"),
    [
        ("mysite", None),
        ("my-site-2", None),
        ("ab", "too_short"),
        ("-bad", "invalid"),
        ("bad-", "invalid"),
        ("a--b", "invalid"),
        ("xn--80ak6aa92e", "invalid"),
        ("under_score", "invalid"),
        ("a" * 41, "invalid"),
        ("admin", "reserved"),
        ("my", "too_short"),
        ("webmail", "reserved"),
        ("login-xosting", "reserved"),
        ("xostingnet", "reserved"),
        ("xs12", "reserved"),
        ("xsite", None),
    ],
)
def test_label_rules(label, problem):
    assert label_problem(label) == problem


def test_free_address_has_exactly_one_label():
    assert is_free_address("shop.xosting.net", "xosting.net")
    assert not is_free_address("a.shop.xosting.net", "xosting.net")
    assert not is_free_address("xosting.net", "xosting.net")
    assert not is_free_address("shopxosting.net", "xosting.net")
    assert slugify("Mening_Saytim!.uz") == "mening-saytim"


# ---------------------------------------------------------------- provisioning
def test_own_domain_gets_free_address_as_alias(client, staff_headers, customer_id, ispmanager):
    body = _create(client, staff_headers, customer_id, "shop.uz").json()["account"]

    assert body["domain"] == "shop.uz"
    assert body["free_subdomain"] == "xs1.xosting.net"
    site = _site_call(ispmanager)
    assert site["name"] == "shop.uz"
    assert site["aliases"] == "www.shop.uz xs1.xosting.net"


def test_free_address_alone_is_the_site(client, staff_headers, customer_id, ispmanager):
    body = _create(client, staff_headers, customer_id, "mening-saytim.xosting.net").json()

    assert body["account"]["domain"] == "mening-saytim.xosting.net"
    assert body["account"]["free_subdomain"] == "mening-saytim.xosting.net"
    site = _site_call(ispmanager)
    assert site["name"] == "mening-saytim.xosting.net"
    assert site["aliases"] == ""  # no www.<name>.xosting.net


def test_free_addresses_are_numbered(client, staff_headers, customer_id, ispmanager):
    _create(client, staff_headers, customer_id, "shop.uz")
    second = _create(client, staff_headers, customer_id, "shop.com").json()["account"]
    auto = _create(client, staff_headers, customer_id, "xs.xosting.net").json()["account"]

    assert second["free_subdomain"] == "xs2.xosting.net"
    assert auto["domain"] == auto["free_subdomain"] == "xs3.xosting.net"
    # a released number is not handed out below the highest one in use
    client.delete(f"{URL}/{second['id']}", headers=staff_headers)
    fourth = _create(client, staff_headers, customer_id, "xs.xosting.net").json()["account"]
    assert fourth["domain"] == "xs4.xosting.net"


def test_numbered_addresses_cannot_be_ordered_by_name(client, staff_headers, customer_id):
    assert _create(client, staff_headers, customer_id, "xs7.xosting.net").status_code == 422


def test_platform_names_cannot_be_ordered(client, staff_headers, customer_id):
    for domain in ("admin.xosting.net", "xosting.net", "a.b.xosting.net", "ab.xosting.net"):
        assert _create(client, staff_headers, customer_id, domain).status_code == 422, domain


def test_reserved_seed_gets_a_numbered_free_address(client, staff_headers, customer_id):
    body = _create(client, staff_headers, customer_id, "admin.uz").json()["account"]
    assert body["free_subdomain"] == "xs1.xosting.net"


def test_taken_free_address_conflicts_for_staff(client, staff_headers, customer_id):
    _create(client, staff_headers, customer_id, "shop.xosting.net")
    assert _create(client, staff_headers, customer_id, "shop.xosting.net").status_code == 409


def test_terminate_releases_the_free_address(client, staff_headers, customer_id):
    account = _create(client, staff_headers, customer_id, "shop.uz").json()["account"]
    gone = client.delete(f"{URL}/{account['id']}", headers=staff_headers).json()

    assert gone["free_subdomain"] is None
    again = _create(client, staff_headers, customer_id, "shop.xosting.net")
    assert again.status_code == 202, again.text


# ---------------------------------------------------------------- availability
def _available(client, headers, domain):
    response = client.get(f"{URL}/availability", params={"domain": domain}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_availability(client, staff_headers, customer_id, customer_headers):
    assert _available(client, customer_headers, "mysite") == {
        "domain": "mysite.xosting.net",
        "available": True,
        "reason": None,
        "free_subdomain": "mysite.xosting.net",
        "is_free_address": True,
    }
    own = _available(client, customer_headers, "Shop.UZ")
    assert (own["domain"], own["available"], own["free_subdomain"]) == (
        "shop.uz",
        True,
        "xs1.xosting.net",
    )
    auto = _available(client, customer_headers, "xs")
    assert (auto["domain"], auto["available"], auto["free_subdomain"]) == (
        "xs1.xosting.net",
        True,
        "xs1.xosting.net",
    )
    assert own["is_free_address"] is False

    _create(client, staff_headers, customer_id, "shop.uz")
    _create(client, staff_headers, customer_id, "shop.xosting.net")
    taken = _available(client, customer_headers, "shop")
    assert (taken["available"], taken["reason"], taken["free_subdomain"]) == (
        False,
        "taken",
        "xs2.xosting.net",
    )
    hosted = _available(client, customer_headers, "shop.uz")
    assert (hosted["available"], hosted["reason"]) == (False, "taken")

    assert _available(client, customer_headers, "admin")["reason"] == "reserved"
    assert _available(client, customer_headers, "ab")["reason"] == "too_short"
    assert _available(client, customer_headers, "bad name!")["reason"] == "invalid"


def test_availability_needs_a_login(client):
    assert client.get(f"{URL}/availability", params={"domain": "x"}).status_code == 401


# ---------------------------------------------------------------- consumer
def test_paid_order_for_a_taken_free_address_gets_the_nearest_one(
    client, staff_headers, customer_id, ispmanager
):
    _create(client, staff_headers, customer_id, "shop.xosting.net")
    consumer = BillingEventConsumer(client.app.state, name="test")
    sub = str(uuid.uuid4())

    client.portal.call(consumer.handle, activated(customer_id, sub, domain="shop.xosting.net"))

    accounts = client.get(URL, params={"scope": "all"}, headers=staff_headers).json()["items"]
    mine = next(a for a in accounts if a["subscription_id"] == sub)
    assert mine["domain"] == mine["free_subdomain"] == "xs1.xosting.net"
    assert mine["status"] == "active"


def test_paid_order_for_a_reserved_address_is_rejected(client, customer_id):
    consumer = BillingEventConsumer(client.app.state, name="test")
    with pytest.raises(PermanentError):
        client.portal.call(
            consumer.handle, activated(customer_id, str(uuid.uuid4()), domain="admin.xosting.net")
        )


# ---------------------------------------------------------------- panel login
def test_owner_gets_one_click_panel_login(
    client, staff_headers, customer_id, customer_headers, ispmanager
):
    account = _create(client, staff_headers, customer_id, "shop.uz").json()["account"]

    response = client.post(f"{URL}/{account['id']}/login", headers=customer_headers)

    assert response.status_code == 200, response.text
    url = urlsplit(response.json()["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://panel.test:1500/ispmgr"
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert query["func"] == "auth"
    assert query["username"] == account["panel_username"]
    assert len(query["key"]) == 64
    assert ispmanager.users[account["panel_username"]]["key"] == query["key"]
    # a new key every time
    again = client.post(f"{URL}/{account['id']}/login", headers=customer_headers).json()["url"]
    assert again != response.json()["url"]


def test_panel_login_is_only_for_the_owner_and_active_accounts(
    client, staff_headers, customer_id, customer_headers
):
    account = _create(client, staff_headers, customer_id, "shop.uz").json()["account"]
    stranger = {"Authorization": f"Bearer {make_token(str(uuid.uuid4()))}"}
    assert client.post(f"{URL}/{account['id']}/login", headers=stranger).status_code == 404

    client.post(f"{URL}/{account['id']}/suspend", headers=staff_headers)
    blocked = client.post(f"{URL}/{account['id']}/login", headers=customer_headers)
    assert blocked.status_code == 409


def test_panel_login_reports_a_panel_outage(
    client, staff_headers, customer_id, customer_headers, ispmanager
):
    account = _create(client, staff_headers, customer_id, "shop.uz").json()["account"]
    ispmanager.fail_with = {"$type": "locked", "msg": {"$": "locked"}}
    assert client.post(f"{URL}/{account['id']}/login", headers=customer_headers).status_code == 502
