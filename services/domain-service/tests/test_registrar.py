"""Registrar integration: prices, search, orders, paid jobs, admin controls."""

import json
import uuid
from decimal import Decimal

import pytest

from app import pricing, registrar
from app.models import Domain, JobState, PricingSettings, TldPrice

from .conftest import make_token

URL = "/api/v1/domains"
ADMIN = f"{URL}/admin"
RATE = Decimal("12000")


@pytest.fixture(autouse=True)
def fixed_rate(monkeypatch):
    async def fake_rate(client=None):
        return RATE, "04.12.2026"

    monkeypatch.setattr(pricing, "fetch_cbu_rate", fake_rate)


def run(client, fn, *args):
    """Run ``fn(session, *args)`` inside the app's event loop."""

    async def call():
        async with client.app.state.sessionmaker() as session:
            return await fn(session, *args)

    return client.portal.call(call)


def synced(client, staff_headers):
    response = client.post(f"{ADMIN}/sync", headers=staff_headers)
    assert response.status_code == 200, response.text
    return response.json()


def user(uid=None):
    uid = uid or str(uuid.uuid4())
    return uid, {"Authorization": f"Bearer {make_token(uid)}"}


def paid(client, domain, user_id, plan="domain-registration", etype="subscription.activated"):
    event = {"type": etype, "user_id": user_id, "id": uuid.uuid4().hex}
    payload = {
        "service_type": "domain",
        "plan_code": plan,
        "resource_ref": domain,
        "subscription_id": str(uuid.uuid4()),
    }

    async def handle(session):
        return await registrar.handle_event(session, client.app.state, event, payload)

    return run(client, lambda s: handle(s))


def jobs(client):
    async def go(session):
        return await registrar.run_jobs(session, client.app.state, client.app.state.registrar)

    return run(client, go)


def row(client, name):
    async def get(session):
        from sqlalchemy import select

        return await session.scalar(select(Domain).where(Domain.name == name))

    return run(client, get)


def events(client, etype):
    redis = client.app.state.redis

    async def read():
        return await redis.xrange("xosting.events")

    out = []
    for _id, fields in client.portal.call(read):
        if fields[b"type"].decode() == etype:
            out.append(json.loads(fields[b"payload"]))
    return out


# ------------------------------------------------------------------ pricing
def test_sell_price_formula():
    # 10 USD x 12 000 x 1.15 = 138 000 exactly; anything above rounds UP to 1 000
    assert pricing.sell_price(Decimal("10"), RATE, Decimal("15"), 1000) == Decimal("138000")
    assert pricing.sell_price(Decimal("10.01"), RATE, Decimal("15"), 1000) == Decimal("139000")
    assert pricing.sell_price(None, RATE, Decimal("15"), 1000) is None


def test_sync_prices_with_15_percent_markup(client, staff_headers):
    settings = synced(client, staff_headers)
    assert settings["connected"] and settings["rate"] == "12000.00"
    assert settings["markup_percent"] == "15.00"
    tlds = {t["tld"]: t for t in client.get(f"{URL}/tlds").json()}
    assert tlds["com"]["register"] == "138000"  # 10 x 12 000 x 1.15
    assert tlds["com"]["renew"] == "151800" or tlds["com"]["renew"] == "152000"
    assert tlds["uz"]["register"] == "60000"  # sold by hand, typed price
    assert "zzz" not in tlds  # not in the default list: staff enables it
    assert "ai" not in tlds  # no one-year registration
    # billing reads the same list from Redis
    doc = json.loads(client.portal.call(client.app.state.redis.get, pricing.PRICES_KEY))
    assert doc["tlds"]["com"]["register"] == "138000"


def test_admin_changes_markup_and_overrides(client, staff_headers):
    current = synced(client, staff_headers)
    body = {
        k: current[k]
        for k in (
            "markup_percent",
            "round_to",
            "rate_mode",
            "manual_rate",
            "auto_register",
            "registrant_mode",
            "company_contact",
        )
    }
    body["markup_percent"] = "20"
    assert client.put(f"{ADMIN}/settings", json=body, headers=staff_headers).status_code == 200
    com = next(t for t in client.get(f"{URL}/tlds").json() if t["tld"] == "com")
    assert com["register"] == "144000"  # 10 x 12 000 x 1.20

    # per-zone manual price wins; clearing it goes back to the formula
    r = client.put(f"{ADMIN}/tlds/com", json={"manual_register": "99000"}, headers=staff_headers)
    assert r.json()["price_register"] == "99000"
    r = client.put(f"{ADMIN}/tlds/com", json={"clear": ["manual_register"]}, headers=staff_headers)
    assert r.json()["price_register"] == "144000"

    # enabling a zone + manual exchange rate
    client.put(f"{ADMIN}/tlds/zzz", json={"enabled": True}, headers=staff_headers)
    body.update(rate_mode="manual", manual_rate="13000")
    client.put(f"{ADMIN}/settings", json=body, headers=staff_headers)
    zzz = next(t for t in client.get(f"{URL}/tlds").json() if t["tld"] == "zzz")
    assert zzz["register"] == "78000"  # 5 x 13 000 x 1.20
    assert client.put(f"{ADMIN}/settings", json=body, headers={}).status_code == 401
    customer = user()[1]
    assert client.put(f"{ADMIN}/settings", json=body, headers=customer).status_code == 403


def test_add_manual_zone_and_bulk(client, staff_headers):
    synced(client, staff_headers)
    r = client.post(
        f"{ADMIN}/tlds", json={"tld": "tj", "manual_register": "90000"}, headers=staff_headers
    )
    assert r.status_code == 201 and r.json()["provider"] == "manual"
    r = client.post(
        f"{ADMIN}/tlds/bulk", json={"tlds": ["net", "ai"], "enabled": True}, headers=staff_headers
    )
    assert r.json() == {"changed": 1, "skipped": 1}  # .ai has no price
    page = client.get(f"{ADMIN}/tlds", params={"q": "tj"}, headers=staff_headers).json()
    assert page["total"] == 1


# ------------------------------------------------------------------- search
def test_search_shows_popular_zones_with_prices(client, staff_headers):
    synced(client, staff_headers)
    out = client.get(f"{URL}/search", params={"q": "google"}).json()
    by = {r["domain"]: r for r in out["results"]}
    assert out["exact"] is None and out["label"] == "google"
    assert by["google.com"]["status"] == "taken"
    assert by["google.net"]["status"] == "available"
    assert by["google.net"]["register"] == "166000"  # 12 x 12 000 x 1.15 = 165 600 -> up

    exact = client.get(f"{URL}/search", params={"q": "https://My-Brand.io/page"}).json()
    assert exact["exact"]["domain"] == "my-brand.io" and exact["exact"]["status"] == "available"
    assert all(r["tld"] != "io" for r in exact["results"])

    assert client.get(f"{URL}/search", params={"q": "shop.xosting.net"}).status_code == 422
    assert client.get(f"{URL}/search", params={"q": "x.nosuchzone"}).status_code == 422


def test_premium_names_are_not_sold(client, staff_headers):
    synced(client, staff_headers)
    client.put(f"{ADMIN}/tlds/zzz", json={"enabled": True}, headers=staff_headers)
    client.app.state.registrar  # noqa: B018
    customer_id, headers = user()
    # best.ai is premium at the registrar, but .ai is not sold at all here
    assert client.post(URL, json={"name": "best.ai"}, headers=headers).status_code == 422


# ------------------------------------------------------- order -> registered
def test_paid_registration_is_completed_automatically(client, staff_headers, registry):
    synced(client, staff_headers)
    contact = {
        "firstName": "Xosting",
        "lastName": "Net",
        "email": "domains@xosting.net",
        "phone": "+998.901234567",
        "country": "UZ",
        "city": "Toshkent",
        "address1": "Amir Temur 1",
    }
    s = client.get(f"{ADMIN}/settings", headers=staff_headers).json()
    s["company_contact"] = contact
    s = client.put(f"{ADMIN}/settings", json=s, headers=staff_headers).json()
    assert s["company_contact_complete"]

    customer_id, headers = user()
    order = client.post(URL, json={"name": "Yangi-Sayt.com"}, headers=headers)
    assert order.status_code == 201, order.text
    assert order.json()["stage"] == "awaiting_payment"
    # ordering again before paying is fine (same customer)
    assert client.post(URL, json={"name": "yangi-sayt.com"}, headers=headers).status_code == 201
    # another customer cannot take it
    assert client.post(URL, json={"name": "yangi-sayt.com"}, headers=user()[1]).status_code == 409

    assert paid(client, "yangi-sayt.com", customer_id) == "register-queued"
    jobs(client)  # submit
    d = row(client, "yangi-sayt.com")
    assert d.job_state == JobState.SUBMITTED and d.operation_id
    listed = client.get(URL, headers=headers).json()[0]
    assert listed["stage"] == "registering"

    jobs(client)  # still pending at the registry: nothing changes yet
    registry.complete()
    run(client, _due_now, "yangi-sayt.com")
    jobs(client)
    d = row(client, "yangi-sayt.com")
    assert d.status == "active" and d.job_state == JobState.DONE
    assert d.expires_at.year == 2027
    assert registry.domains["yangi-sayt.com"]["nameservers"]["hosts"] == [
        "ns1.xosting.net",
        "ns2.xosting.net",
    ]
    assert events(client, "domain.registered")[0]["domain"] == "yangi-sayt.com"
    # the same paid event delivered twice does nothing
    assert paid(client, "yangi-sayt.com", customer_id) == "already-handled"

    # renewal paid later
    assert (
        paid(client, "yangi-sayt.com", customer_id, etype="subscription.renewed") == "renew-queued"
    )
    jobs(client)
    registry.complete()
    run(client, _due_now, "yangi-sayt.com")
    jobs(client)
    d = row(client, "yangi-sayt.com")
    assert d.expires_at.year == 2028 and events(client, "domain.renewed")

    # transfer-out code
    code = client.post(f"{URL}/{d.id}/auth-code", headers=headers)
    assert code.status_code == 200 and code.json()["auth_code"] == "Xy7#code"
    # nameserver change goes to the registry
    r = client.patch(
        f"{URL}/{d.id}", json={"nameservers": ["ns1.cloud.uz", "ns2.cloud.uz"]}, headers=headers
    )
    assert r.status_code == 200
    assert registry.domains["yangi-sayt.com"]["nameservers"]["hosts"] == [
        "ns1.cloud.uz",
        "ns2.cloud.uz",
    ]


async def _due_now(session, name):
    from sqlalchemy import select

    d = await session.scalar(select(Domain).where(Domain.name == name))
    d.next_attempt_at = None
    await session.commit()


def test_missing_company_contact_holds_the_job(client, staff_headers):
    synced(client, staff_headers)
    customer_id, headers = user()
    client.post(URL, json={"name": "kutish.com"}, headers=headers)
    paid(client, "kutish.com", customer_id)
    jobs(client)
    d = row(client, "kutish.com")
    assert d.job_state == JobState.HELD and "contact" in d.last_error
    assert events(client, "domain.action_required")[0]["reason"] == "held"
    page = client.get(f"{ADMIN}/domains", params={"state": "action"}, headers=staff_headers).json()
    assert page["needs_action"] == 1 and page["items"][0]["name"] == "kutish.com"
    # customers never see registrar errors
    assert "last_error" not in client.get(URL, headers=headers).json()[0]


def test_registrar_errors_retry_then_fail(client, staff_headers, registry):
    synced(client, staff_headers)
    s = client.get(f"{ADMIN}/settings", headers=staff_headers).json()
    s["company_contact"] = {
        "firstName": "X",
        "lastName": "N",
        "email": "d@xosting.net",
        "phone": "+998.901234567",
        "country": "UZ",
        "city": "Toshkent",
        "address1": "1",
    }
    client.put(f"{ADMIN}/settings", json=s, headers=staff_headers)
    customer_id, headers = user()
    client.post(URL, json={"name": "xato.com"}, headers=headers)
    paid(client, "xato.com", customer_id)
    registry.fail_next["/domains/xato.com"] = 503
    jobs(client)
    d = row(client, "xato.com")
    assert d.job_state == JobState.QUEUED and d.attempts == 1 and d.next_attempt_at
    run(client, _due_now, "xato.com")
    registry.taken.add("xato.com")  # someone else registered it meanwhile
    jobs(client)
    d = row(client, "xato.com")
    assert d.job_state == JobState.FAILED and "not available" in d.last_error
    assert client.get(URL, headers=headers).json()[0]["stage"] == "delayed"
    # staff cancels it (and refunds in billing)
    r = client.post(f"{ADMIN}/domains/{d.id}/cancel", headers=staff_headers)
    assert r.json()["status"] == "cancelled"


def test_manual_zone_waits_for_staff(client, staff_headers):
    synced(client, staff_headers)
    customer_id, headers = user()
    assert client.post(URL, json={"name": "mening.uz"}, headers=headers).status_code == 201
    paid(client, "mening.uz", customer_id)
    jobs(client)
    d = row(client, "mening.uz")
    assert d.job_state == JobState.MANUAL
    assert events(client, "domain.action_required")[0]["reason"] == "manual"
    assert client.get(URL, headers=headers).json()[0]["stage"] == "registering"
    r = client.post(f"{ADMIN}/domains/{d.id}/complete", json={}, headers=staff_headers)
    assert r.json()["status"] == "active" and events(client, "domain.registered")


def test_transfer_in(client, staff_headers, registry):
    synced(client, staff_headers)
    s = client.get(f"{ADMIN}/settings", headers=staff_headers).json()
    s["company_contact"] = {
        "firstName": "X",
        "lastName": "N",
        "email": "d@xosting.net",
        "phone": "+998.901234567",
        "country": "UZ",
        "city": "Toshkent",
        "address1": "1",
    }
    client.put(f"{ADMIN}/settings", json=s, headers=staff_headers)
    customer_id, headers = user()
    # a free name cannot be transferred, and the code is required
    assert (
        client.post(
            URL, json={"name": "bosh.com", "action": "transfer", "auth_code": "x"}, headers=headers
        ).status_code
        == 409
    )
    assert (
        client.post(
            URL, json={"name": "taken.com", "action": "transfer"}, headers=headers
        ).status_code
        == 422
    )
    r = client.post(
        URL,
        json={"name": "taken.com", "action": "transfer", "auth_code": "EPP-123"},
        headers=headers,
    )
    assert r.status_code == 201 and r.json()["stage"] == "awaiting_payment"
    paid(client, "taken.com", customer_id, plan="domain-transfer")
    jobs(client)
    registry.complete()
    run(client, _due_now, "taken.com")
    jobs(client)
    assert row(client, "taken.com").status == "active"
    assert events(client, "domain.transferred")


def test_owner_details_when_customer_is_registrant(client, staff_headers):
    synced(client, staff_headers)
    s = client.get(f"{ADMIN}/settings", headers=staff_headers).json()
    s["registrant_mode"] = "customer"
    client.put(f"{ADMIN}/settings", json=s, headers=staff_headers)
    customer_id, headers = user()
    assert client.get(f"{URL}/contact", headers=headers).json() == {
        "required": True,
        "contact": None,
    }
    assert client.post(URL, json={"name": "egasi.com"}, headers=headers).status_code == 428
    contact = {
        "first_name": "Ali",
        "last_name": "Valiyev",
        "email": "ali@example.uz",
        "phone": "90 123 45 67",
        "city": "Toshkent",
        "address": "Chilonzor 5",
    }
    r = client.put(f"{URL}/contact", json=contact, headers=headers)
    assert r.status_code == 200 and r.json()["contact"]["phone"] == "+998901234567"
    assert client.post(URL, json={"name": "egasi.com"}, headers=headers).status_code == 201
    paid(client, "egasi.com", customer_id)
    jobs(client)
    assert row(client, "egasi.com").job_state == JobState.SUBMITTED


def test_switching_auto_registration_off_holds_paid_orders(client, staff_headers):
    synced(client, staff_headers)
    s = client.get(f"{ADMIN}/settings", headers=staff_headers).json()
    s["auto_register"] = False
    client.put(f"{ADMIN}/settings", json=s, headers=staff_headers)
    customer_id, headers = user()
    client.post(URL, json={"name": "toxta.com"}, headers=headers)
    paid(client, "toxta.com", customer_id)
    jobs(client)
    d = row(client, "toxta.com")
    assert d.job_state == JobState.HELD and "switched off" in d.last_error
    assert (
        client.post(f"{ADMIN}/domains/{d.id}/retry", headers=staff_headers).json()["job_state"]
        == "queued"
    )


def test_registrar_test_button(client, staff_headers):
    assert client.post(f"{ADMIN}/test", headers=staff_headers).json()["ok"] is True


def test_models_importable():
    assert PricingSettings and TldPrice


def test_without_registrar_the_old_list_stays_on_sale(tmp_path, monkeypatch):
    """Before the API key is set: .com etc. keep their old prices; paid orders wait."""
    import httpx
    from fakeredis import aioredis as fake_aioredis
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    from app.rdap import RDAPClient
    from app.registrar_api import RegistrarAPI

    from .conftest import JWT_SECRET

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}",
        db_auto_create=True,
        jwt_secret=JWT_SECRET,
    )
    app = create_app(
        settings,
        redis_client=fake_aioredis.FakeRedis(),
        rdap=RDAPClient(
            "https://rdap.test", transport=httpx.MockTransport(lambda r: httpx.Response(404))
        ),
        registrar_api=RegistrarAPI("", "", ""),
    )
    staff = {"Authorization": f"Bearer {make_token(str(uuid.uuid4()), 'staff')}"}
    with TestClient(app) as client:
        s = client.post(f"{ADMIN}/sync", headers=staff).json()
        assert s["connected"] is False and "not connected" in s["last_sync_error"]
        tlds = {t["tld"]: t["register"] for t in client.get(f"{URL}/tlds").json()}
        assert tlds["com"] == "165000" and tlds["uz"] == "60000"
        doc = json.loads(client.portal.call(client.app.state.redis.get, pricing.PRICES_KEY))
        assert doc["tlds"]["com"]["register"] == "165000"
        customer_id, headers = user()
        assert client.post(URL, json={"name": "kalitsiz.com"}, headers=headers).status_code == 201
        paid(client, "kalitsiz.com", customer_id)
        jobs(client)
        d = row(client, "kalitsiz.com")
        assert d.job_state == JobState.HELD and "not connected" in d.last_error
        assert client.get(URL, headers=headers).json()[0]["stage"] == "registering"


def test_staff_can_price_the_starting_zones_before_the_first_sync(client):
    """No registrar yet: .com is listed (temporary price), editable, and reverts when cleared."""
    staff = {"Authorization": f"Bearer {make_token(str(uuid.uuid4()), 'staff')}"}
    zones = {z["tld"]: z for z in client.get(f"{ADMIN}/tlds", headers=staff).json()["items"]}
    assert zones["com"]["temporary"] is True and zones["com"]["price_register"] == "165000"
    assert client.get(f"{ADMIN}/settings", headers=staff).json()["zones_sellable"] == 5

    r = client.put(f"{ADMIN}/tlds/com", json={"manual_register": "150000"}, headers=staff)
    assert r.status_code == 200 and r.json()["price_register"] == "150000"
    prices = {t["tld"]: t["register"] for t in client.get(f"{URL}/tlds").json()}
    assert prices["com"] == "150000"

    r = client.put(f"{ADMIN}/tlds/com", json={"clear": ["manual_register"]}, headers=staff)
    assert r.status_code == 200 and r.json()["temporary"] is True
    prices = {t["tld"]: t["register"] for t in client.get(f"{URL}/tlds").json()}
    assert prices["com"] == "165000"

    assert client.put(f"{ADMIN}/tlds/io", json={"enabled": False}, headers=staff).status_code == 200
    assert "io" not in {t["tld"] for t in client.get(f"{URL}/tlds").json()}
