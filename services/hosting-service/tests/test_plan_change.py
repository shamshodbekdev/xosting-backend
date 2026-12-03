"""Plan upgrades/downgrades: the fit check billing asks for, and the panel switch."""

import uuid

import pytest

from app.consumer import PermanentError

from .conftest import INTERNAL_TOKEN, make_token
from .test_consumer import accounts, activated, event, stream_events

FIT = "/internal/v1/hosting/subscriptions/{}/plan-fit"
INTERNAL = {"X-Internal-Token": INTERNAL_TOKEN}


@pytest.fixture
def run(client):
    return lambda fn, *a: client.portal.call(fn, *a)


@pytest.fixture
def consumer(client):
    from app.consumer import BillingEventConsumer

    return BillingEventConsumer(client.app.state, name="test")


@pytest.fixture
def account(client, consumer, run, staff_headers, customer_id):
    sub = str(uuid.uuid4())
    run(consumer.handle, activated(customer_id, sub, plan="hosting-business", domain="shop.uz"))
    [acc] = accounts(client, staff_headers)
    return acc


def changed(user_id, sub, plan, service_type="hosting"):
    return event(
        "subscription.plan_changed",
        user_id,
        subscription_id=sub,
        plan_code=plan,
        service_type=service_type,
    )


def test_fit_is_internal_only(client, account, customer_headers):
    url = FIT.format(account["subscription_id"])
    assert client.get(url, params={"plan_code": "hosting-start"}).status_code == 403
    wrong = {"X-Internal-Token": "nope"}
    assert client.get(url, params={"plan_code": "hosting-start"}, headers=wrong).status_code == 403
    assert (
        client.get(url, params={"plan_code": "hosting-start"}, headers=customer_headers).status_code
        == 403
    )


def test_downgrade_that_fits_and_one_that_does_not(client, account, ispmanager):
    url = FIT.format(account["subscription_id"])
    user = account["panel_username"]
    ispmanager.usage[user] = {"disk_mb": 300, "sites": 1, "mailboxes": 1, "databases": 1}
    ok = client.get(url, params={"plan_code": "hosting-start"}, headers=INTERNAL).json()
    assert ok == {"account_id": account["id"], "fits": True, "problems": []}

    ispmanager.usage[user] = {"disk_mb": 9000, "sites": 3, "mailboxes": 4, "databases": 2}
    bad = client.get(url, params={"plan_code": "hosting-start"}, headers=INTERNAL).json()
    assert bad["fits"] is False
    assert bad["problems"] == [
        {"resource": "disk_mb", "used": 9000, "limit": 5120},
        {"resource": "sites", "used": 3, "limit": 1},
        {"resource": "mailboxes", "used": 4, "limit": 1},
        {"resource": "databases", "used": 2, "limit": 1},
    ]
    # an upgrade (unlimited where it matters) always fits
    up = client.get(url, params={"plan_code": "hosting-ultimate"}, headers=INTERNAL).json()
    assert up["fits"] is True


def test_fit_errors(client, account):
    unknown = FIT.format(uuid.uuid4())
    assert (
        client.get(unknown, params={"plan_code": "hosting-start"}, headers=INTERNAL).status_code
        == 404
    )
    url = FIT.format(account["subscription_id"])
    assert client.get(url, params={"plan_code": "vps-1"}, headers=INTERNAL).status_code == 409


def test_plan_change_event_moves_the_panel_account(
    client, consumer, run, account, ispmanager, staff_headers, customer_id, redis_client
):
    user = account["panel_username"]
    run(consumer.handle, changed(customer_id, account["subscription_id"], "hosting-premium"))

    panel = ispmanager.users[user]
    assert panel["preset"] == "premium"
    assert panel["limits"]["limit_quota"] == "40960"
    assert panel["limits"]["limit_cl_cpu"] == "150"
    assert panel["limits"]["limit_cl_pmem"] == "2048"
    assert panel["limits_applied"] is True  # inode limit re-applied from the new preset
    [acc] = accounts(client, staff_headers)
    assert acc["plan_code"] == "hosting-premium"
    [evt] = stream_events(run, redis_client, "hosting.account.plan_changed")
    assert b"hosting-business" in evt[b"payload"] and b"hosting-premium" in evt[b"payload"]

    # repeated delivery is harmless and announces nothing new
    run(consumer.handle, changed(customer_id, account["subscription_id"], "hosting-premium"))
    assert len(stream_events(run, redis_client, "hosting.account.plan_changed")) == 1


def test_plan_change_ignores_other_services_and_rejects_unknown_plans(
    consumer, run, account, ispmanager, customer_id
):
    calls = len(ispmanager.calls)
    run(consumer.handle, changed(customer_id, account["subscription_id"], "vps-1", "vps"))
    assert len(ispmanager.calls) == calls
    with pytest.raises(PermanentError):
        run(consumer.handle, changed(customer_id, account["subscription_id"], "hosting-nope"))


def test_termination_event_names_the_subscription(
    client, run, account, staff_headers, redis_client
):
    assert (
        client.delete(
            f"/api/v1/hosting/accounts/{account['id']}", headers=staff_headers
        ).status_code
        == 200
    )
    [evt] = stream_events(run, redis_client, "hosting.account.terminated")
    assert account["subscription_id"].encode() in evt[b"payload"]


def test_plan_preset_check(client):
    headers = {"X-Internal-Token": INTERNAL_TOKEN}
    ok = client.get("/internal/v1/hosting/plans/hosting-business", headers=headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["preset"] == "business"
    assert client.get("/internal/v1/hosting/plans/hosting-nope", headers=headers).status_code == 404
    assert client.get("/internal/v1/hosting/plans/hosting-business").status_code == 403


def test_owner_sees_the_account_usage(
    client, staff_headers, customer_id, customer_headers, ispmanager
):
    created = client.post(
        "/api/v1/hosting/accounts",
        json={"user_id": customer_id, "plan_code": "hosting-start", "domain": "shop.uz"},
        headers=staff_headers,
    ).json()["account"]
    url = f"/api/v1/hosting/accounts/{created['id']}/usage"
    ispmanager.usage[created["panel_username"]] = {"disk_mb": 1500, "sites": 2, "mailboxes": 3}

    response = client.get(url, headers=customer_headers)

    assert response.status_code == 200, response.text
    resources = {r["resource"]: r for r in response.json()["resources"]}
    assert set(resources) >= {"disk_mb", "sites", "mailboxes", "databases"}
    assert (resources["disk_mb"]["used"], resources["sites"]["used"]) == (1500, 2)
    assert resources["mailboxes"]["used"] == 3
    assert resources["sites"]["limit"] is None or resources["sites"]["limit"] >= 1
    other = client.get(url, headers={"Authorization": f"Bearer {make_token(str(uuid.uuid4()))}"})
    assert other.status_code == 404
