"""Billing events -> hosting accounts (BillingEventConsumer)."""

import json
import uuid

import pytest

from app import consumer as consumer_mod
from app.consumer import GROUP, BillingEventConsumer, PermanentError

STREAM = "xosting.events"


def event(etype: str, user_id: str, **payload) -> dict[str, str]:
    return {
        "id": str(uuid.uuid4()),
        "type": etype,
        "source": "billing-service",
        "occurred_at": "2026-12-02T00:00:00Z",
        "user_id": user_id,
        "payload": json.dumps(payload),
    }


def activated(
    user_id: str,
    sub_id: str,
    plan="hosting-start",
    domain="shop.example.uz",
    service_type="hosting",
):
    return event(
        "subscription.activated",
        user_id,
        subscription_id=sub_id,
        plan_code=plan,
        service_type=service_type,
        resource_ref=domain,
        current_period_end="2027-01-02T00:00:00Z",
    )


@pytest.fixture
def run(client):
    """Run a coroutine function on the app's event loop."""
    return lambda fn, *a: client.portal.call(fn, *a)


@pytest.fixture
def consumer(client):
    return BillingEventConsumer(client.app.state, name="test")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(consumer_mod.asyncio, "sleep", instant)


def accounts(client, staff_headers):
    return client.get(
        "/api/v1/hosting/accounts", params={"scope": "all"}, headers=staff_headers
    ).json()["items"]


def stream_events(run, redis_client, etype):
    entries = run(redis_client.xrange, STREAM)
    return [f for _id, f in entries if f[b"type"] == etype.encode()]


def test_paid_hosting_order_creates_account_with_plan_preset_and_limits(
    client, consumer, run, ispmanager, staff_headers, customer_id, redis_client
):
    sub = str(uuid.uuid4())
    run(consumer.handle, activated(customer_id, sub, plan="hosting-business", domain="WWW.Shop.UZ"))

    [acc] = accounts(client, staff_headers)
    assert acc["status"] == "active"
    assert acc["subscription_id"] == sub
    assert acc["user_id"] == customer_id
    assert acc["plan_code"] == "hosting-business"
    assert acc["domain"] == "shop.uz"
    user_call = next(c for c in ispmanager.calls if c["func"] == "user.edit" and "name" in c)
    assert user_call["preset"] == "business"
    assert ispmanager.users[acc["panel_username"]]["limits_applied"] is True
    assert stream_events(run, redis_client, "hosting.account.provisioned")

    # at-least-once delivery: the same event again changes nothing
    calls = len(ispmanager.calls)
    run(consumer.handle, activated(customer_id, sub, plan="hosting-business", domain="shop.uz"))
    assert len(accounts(client, staff_headers)) == 1
    assert len(ispmanager.calls) == calls


def test_non_hosting_subscriptions_are_ignored(
    client, consumer, run, ispmanager, staff_headers, customer_id
):
    run(
        consumer.handle,
        activated(
            customer_id, str(uuid.uuid4()), plan="domain-registration", service_type="domain"
        ),
    )
    run(
        consumer.handle,
        event(
            "subscription.suspended",
            customer_id,
            subscription_id=str(uuid.uuid4()),
            resource_ref="x.uz",
        ),
    )
    assert accounts(client, staff_headers) == []
    assert ispmanager.calls == []


@pytest.mark.parametrize("plan", ["hosting-express", "staff", "hosting-nope"])
def test_plan_without_preset_is_rejected(
    client, consumer, run, ispmanager, staff_headers, customer_id, redis_client, plan
):
    with pytest.raises(PermanentError):
        run(consumer.handle, activated(customer_id, str(uuid.uuid4()), plan=plan))
    assert accounts(client, staff_headers) == []
    assert ispmanager.calls == []
    assert stream_events(run, redis_client, "hosting.account.failed")


def test_suspend_resume_terminate_follow_billing(
    client, consumer, run, ispmanager, staff_headers, customer_id
):
    sub = str(uuid.uuid4())
    run(consumer.handle, activated(customer_id, sub))
    username = accounts(client, staff_headers)[0]["panel_username"]

    run(consumer.handle, event("subscription.suspended", customer_id, subscription_id=sub))
    assert accounts(client, staff_headers)[0]["status"] == "suspended"
    assert ispmanager.users[username]["active"] is False
    run(consumer.handle, event("subscription.suspended", customer_id, subscription_id=sub))  # again

    run(consumer.handle, event("subscription.reactivated", customer_id, subscription_id=sub))
    assert accounts(client, staff_headers)[0]["status"] == "active"
    assert ispmanager.users[username]["active"] is True

    run(consumer.handle, event("subscription.expired", customer_id, subscription_id=sub))
    assert accounts(client, staff_headers)[0]["status"] == "terminated"
    assert username not in ispmanager.users
    assert ispmanager.funcs()[-3:] == [
        "xosting.release_mysql",
        "xosting.apply_limits",
        "user.delete",
    ]
    assert ispmanager.calls[-2].get("clear") == "yes"  # inode limit removed before the delete
    run(consumer.handle, event("subscription.reactivated", customer_id, subscription_id=sub))
    assert accounts(client, staff_headers)[0]["status"] == "terminated"  # no resurrection


def test_domain_of_terminated_account_can_be_ordered_again(
    client, consumer, run, staff_headers, customer_id
):
    first = str(uuid.uuid4())
    run(consumer.handle, activated(customer_id, first))
    run(consumer.handle, event("subscription.expired", customer_id, subscription_id=first))
    run(consumer.handle, activated(customer_id, str(uuid.uuid4())))
    statuses = sorted((a["status"], a["domain"]) for a in accounts(client, staff_headers))
    assert statuses[0] == ("active", "shop.example.uz")
    assert statuses[1][0] == "terminated" and statuses[1][1].endswith(".terminated")


def test_domain_hosted_by_live_account_is_rejected(
    client, consumer, run, staff_headers, customer_id
):
    run(consumer.handle, activated(customer_id, str(uuid.uuid4())))
    with pytest.raises(PermanentError):
        run(consumer.handle, activated(str(uuid.uuid4()), str(uuid.uuid4())))
    assert len(accounts(client, staff_headers)) == 1


def test_stream_delivery_retries_panel_errors_then_acks(
    client, consumer, run, ispmanager, staff_headers, customer_id, redis_client
):
    run(consumer.ensure_group)
    run(redis_client.xadd, STREAM, activated(customer_id, str(uuid.uuid4())))
    ispmanager.fail_with = {"$type": "access", "msg": {"$": "panel down"}}

    assert run(consumer.poll, None) == 0  # failed: stays pending
    assert run(redis_client.xpending, STREAM, GROUP)["pending"] == 1
    assert accounts(client, staff_headers)[0]["status"] == "failed"

    ispmanager.fail_with = None
    # the pending event is retried and succeeds (our own hosting.* events are read and skipped)
    assert run(consumer.poll, None) >= 1
    assert run(redis_client.xpending, STREAM, GROUP)["pending"] == 0
    assert accounts(client, staff_headers)[0]["status"] == "active"


def test_stream_drops_bad_events_without_blocking(
    client, consumer, run, redis_client, customer_id, staff_headers
):
    run(consumer.ensure_group)
    run(
        redis_client.xadd,
        STREAM,
        {**event("subscription.activated", customer_id), "payload": "not json"},
    )
    run(redis_client.xadd, STREAM, activated(customer_id, str(uuid.uuid4())))
    assert run(consumer.poll, None) == 2
    assert run(redis_client.xpending, STREAM, GROUP)["pending"] == 0
    assert len(accounts(client, staff_headers)) == 1


def test_staff_see_only_their_own_accounts_unless_they_ask_for_all(
    client, consumer, run, staff_headers, customer_id
):
    # a staff member opening my.xosting.net is a customer there: no one else's hosting
    run(
        consumer.handle,
        activated(customer_id, str(uuid.uuid4()), plan="hosting-business", domain="own.uz"),
    )

    mine = client.get("/api/v1/hosting/accounts", headers=staff_headers).json()
    assert mine["items"] == [] and mine["total"] == 0
    assert len(accounts(client, staff_headers)) == 1
    one = client.get(
        "/api/v1/hosting/accounts", params={"user_id": customer_id}, headers=staff_headers
    )
    assert len(one.json()["items"]) == 1
