"""Automatic Let's Encrypt certificates for customer sites."""

import pytest

from app import certificates

URL = "/api/v1/hosting/accounts"
SERVER_IP = "203.0.113.10"


@pytest.fixture
def dns(monkeypatch):
    """Names that point at the server; the rest point elsewhere."""
    here: set[str] = set()

    async def points_here(name, server_ip):
        assert server_ip == SERVER_IP
        return name in here

    monkeypatch.setattr(certificates, "points_here", points_here)
    return here


@pytest.fixture
def auto_ssl(client):
    settings = client.app.state.settings
    client.app.state.settings = settings.model_copy(update={"hosting_server_ip": SERVER_IP})
    yield
    client.app.state.settings = settings


def _create(client, staff_headers, customer_id, domain):
    response = client.post(
        URL,
        json={"user_id": customer_id, "plan_code": "hosting-start", "domain": domain},
        headers=staff_headers,
    )
    assert response.status_code == 202, response.text
    # provisioned in the background, before the response is returned
    account_id = response.json()["account"]["id"]
    return client.get(f"{URL}/{account_id}", headers=staff_headers).json()


def _orders(ispmanager):
    return [c for c in ispmanager.calls if c["func"] == "letsencrypt.generate" and c.get("sok")]


def _redirects(ispmanager):
    return [c for c in ispmanager.calls if c.get("redirect_http") == "on"]


def _sync(client, account_id):
    import uuid

    client.portal.call(certificates.sync_certificate, client.app.state, uuid.UUID(account_id))


def test_site_is_created_with_https(client, staff_headers, customer_id, ispmanager):
    _create(client, staff_headers, customer_id, "shop.xosting.net")
    site = next(c for c in ispmanager.calls if c["func"] == "webdomain.edit")
    assert (site["secure"], site["ssl_cert"]) == ("on", "selfsigned")
    assert (site["srv_gzip"], site["srv_cache"], site["expire_period"]) == ("on", "on", "7")


def test_off_without_server_ip(client, staff_headers, customer_id, ispmanager, dns):
    dns.add("shop.xosting.net")
    _create(client, staff_headers, customer_id, "shop.xosting.net")
    assert _orders(ispmanager) == []


def test_free_address_certificate_and_redirect(
    client, staff_headers, customer_id, ispmanager, dns, auto_ssl
):
    dns.add("shop.xosting.net")
    account = _create(client, staff_headers, customer_id, "shop.xosting.net")
    (order,) = _orders(ispmanager)  # ordered during provisioning
    assert order["su"] == account["panel_username"]
    assert (order["domain_name"], order["domain"]) == ("shop.xosting.net", "shop.xosting.net")

    _sync(client, account["id"])  # still processing: nothing new
    assert len(_orders(ispmanager)) == 1 and _redirects(ispmanager) == []

    ispmanager.cert_state = "issued"
    _sync(client, account["id"])
    (redirect,) = _redirects(ispmanager)
    assert (redirect["elid"], redirect["su"]) == ("shop.xosting.net", account["panel_username"])
    _sync(client, account["id"])  # up to date: no more calls
    assert len(_orders(ispmanager)) == 1 and len(_redirects(ispmanager)) == 1


def test_own_domain_covered_once_its_dns_points_here(
    client, staff_headers, customer_id, ispmanager, dns, auto_ssl
):
    dns.add("mysite.xosting.net")
    account = _create(client, staff_headers, customer_id, "mysite.uz")
    assert account["free_subdomain"] == "mysite.xosting.net"
    (first,) = _orders(ispmanager)
    assert first["domain"] == "mysite.xosting.net"  # the domain does not point here yet

    ispmanager.cert_state = "issued"
    _sync(client, account["id"])
    assert _redirects(ispmanager) == []  # mysite.uz would get a certificate warning

    dns.update({"mysite.uz", "www.mysite.uz"})  # the customer changed the domain's DNS
    _sync(client, account["id"])
    assert _orders(ispmanager)[-1]["domain"] == "mysite.uz www.mysite.uz mysite.xosting.net"
    _sync(client, account["id"])
    assert len(_redirects(ispmanager)) == 1


def test_failed_order_waits_before_retrying(
    client, staff_headers, customer_id, ispmanager, dns, auto_ssl
):
    dns.add("shop.xosting.net")
    account = _create(client, staff_headers, customer_id, "shop.xosting.net")
    ispmanager.cert_state = "failed"
    _sync(client, account["id"])
    _sync(client, account["id"])
    assert len(_orders(ispmanager)) == 1 and _redirects(ispmanager) == []


def test_panel_error_does_not_break_provisioning(
    client, staff_headers, customer_id, ispmanager, dns, auto_ssl, monkeypatch
):
    dns.add("shop.xosting.net")

    async def broken(*args, **kwargs):
        from app.ispmanager import ISPManagerError

        raise ISPManagerError("letsencrypt module is off")

    monkeypatch.setattr(type(client.app.state.ispmanager), "issue_certificate", broken)
    account = _create(client, staff_headers, customer_id, "shop.xosting.net")
    assert account["status"] == "active"
