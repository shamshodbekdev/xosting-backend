"""Website chat: visitors write without an account, operators answer from the admin panel."""

import uuid

import pytest

from .conftest import make_token

PUBLIC = "/api/v1/support/chat/public"
STAFF = "/api/v1/support/chat/staff"


@pytest.fixture
def operator():
    staff_id = str(uuid.uuid4())
    return {"Authorization": f"Bearer {make_token(staff_id, 'staff')}"}


def start(client, **overrides):
    body = {"name": "Aziz", "phone": "90 123-45-67", "message": "Narxlar qanday?", **overrides}
    return client.post(PUBLIC + "/sessions", json=body, headers={"X-Real-IP": "203.0.113.7"})


def test_offline_until_an_operator_sends_a_heartbeat(client, operator, redis_client):
    assert client.get(PUBLIC + "/status").json() == {"online": False, "operators": 0}

    r = client.put(STAFF + "/presence", json={"online": True, "name": "Shamshod"}, headers=operator)
    assert r.status_code == 200
    assert client.get(PUBLIC + "/status").json() == {"online": True, "operators": 1}

    client.put(STAFF + "/presence", json={"online": False}, headers=operator)
    assert client.get(PUBLIC + "/status").json()["online"] is False


def test_presence_expires_without_heartbeat(client, operator, redis_client):
    import asyncio

    client.put(STAFF + "/presence", json={"online": True}, headers=operator)
    keys = asyncio.run(redis_client.keys("support:chat:presence:*"))
    ttl = asyncio.run(redis_client.ttl(keys[0]))
    assert 0 < ttl <= 120


def test_full_conversation(client, operator):
    r = start(client)
    assert r.status_code == 201, r.text
    chat = r.json()
    token = {"X-Chat-Token": chat["token"]}
    assert chat["messages"][0]["author"] == "visitor"

    listed = client.get(STAFF + "/sessions", headers=operator).json()
    assert listed[0]["visitor_name"] == "Aziz"
    assert listed[0]["visitor_phone"] == "+998901234567"
    assert listed[0]["unread"] == 1
    assert listed[0]["last_message"]["body"] == "Narxlar qanday?"

    detail = client.get(f"{STAFF}/sessions/{chat['id']}", headers=operator).json()
    assert detail["ip"] == "203.0.113.7"
    assert client.get(STAFF + "/sessions", headers=operator).json()[0]["unread"] == 0

    client.put(STAFF + "/presence", json={"online": True, "name": "Shamshod"}, headers=operator)
    r = client.post(
        f"{STAFF}/sessions/{chat['id']}/messages", json={"body": "Start 12 000"}, headers=operator
    )
    assert r.status_code == 201
    assert r.json()["staff_name"] == "Shamshod"

    after = chat["messages"][0]["created_at"]
    polled = client.get(f"{PUBLIC}/sessions/{chat['id']}", params={"after": after}, headers=token)
    assert [m["body"] for m in polled.json()["messages"]] == ["Start 12 000"]
    assert polled.json()["online"] is True

    r = client.post(
        f"{PUBLIC}/sessions/{chat['id']}/messages", json={"body": "Rahmat"}, headers=token
    )
    assert r.status_code == 201
    everything = client.get(f"{PUBLIC}/sessions/{chat['id']}", headers=token).json()["messages"]
    assert [m["author"] for m in everything] == ["visitor", "staff", "visitor"]


def test_token_is_required_and_checked(client):
    chat = start(client).json()
    url = f"{PUBLIC}/sessions/{chat['id']}"
    assert client.get(url).status_code == 422
    assert client.get(url, headers={"X-Chat-Token": "x" * 40}).status_code == 404
    other = start(client, name="Boshqa").json()
    assert client.get(url, headers={"X-Chat-Token": other["token"]}).status_code == 404


def test_closing_and_reopening(client, operator):
    chat = start(client).json()
    r = client.patch(f"{STAFF}/sessions/{chat['id']}", json={"status": "closed"}, headers=operator)
    assert r.json()["status"] == "closed"
    assert client.get(STAFF + "/sessions", headers=operator).json() == []
    assert len(client.get(STAFF + "/sessions?status=closed", headers=operator).json()) == 1

    client.post(
        f"{PUBLIC}/sessions/{chat['id']}/messages",
        json={"body": "Yana savol"},
        headers={"X-Chat-Token": chat["token"]},
    )
    assert len(client.get(STAFF + "/sessions", headers=operator).json()) == 1


@pytest.mark.parametrize(
    "overrides",
    [{"phone": "12"}, {"name": " "}, {"message": "   "}, {"message": "x" * 2001}],
)
def test_invalid_start_is_refused(client, overrides):
    assert start(client, **overrides).status_code == 422


def test_honeypot_and_rate_limit(client):
    assert start(client, website="http://spam").status_code == 400
    codes = [start(client).status_code for _ in range(8)]
    assert codes.count(201) == 6  # 6 per hour per address; the honeypot try does not count
    assert codes[-1] == 429


def test_customers_cannot_use_staff_endpoints(client, customer_headers):
    assert client.get(STAFF + "/sessions", headers=customer_headers).status_code == 403
    r = client.put(STAFF + "/presence", json={"online": True}, headers=customer_headers)
    assert r.status_code == 403
    assert client.get(STAFF + "/sessions").status_code in (401, 403)
