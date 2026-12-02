"""Events and stats feeding the business Telegram notifications."""

import json

import pytest
from fastapi.testclient import TestClient
from xosting_shared.events import DEFAULT_STREAM

from app.config import Settings
from app.main import create_app

from .conftest import JWT_SECRET

URL = "/api/v1/support/tickets"


async def _events(redis_client, event_type):
    return [
        json.loads(f[b"payload"])
        for _, f in await redis_client.xrange(DEFAULT_STREAM)
        if f[b"type"].decode() == event_type
    ]


async def test_ticket_events_carry_full_text_and_customer_replies_are_published(
    client, customer_headers, staff_headers, redis_client
):
    body = "Sayt ochilmayapti <b>tez</b> yordam bering\n" + "x" * 5000
    ticket = client.post(
        URL,
        json={"subject": "Down", "department": "technical", "priority": "urgent", "body": body},
        headers=customer_headers,
    ).json()

    (created,) = await _events(redis_client, "support.ticket.created")
    assert created["body"] == body  # full text, not a preview
    assert created["number"] == ticket["id"].replace("-", "")[:8].upper()
    assert created["priority"] == "urgent"

    client.post(f"{URL}/{ticket['id']}/messages", json={"body": "Ok"}, headers=staff_headers)
    client.post(
        f"{URL}/{ticket['id']}/messages", json={"body": "Rahmat!"}, headers=customer_headers
    )

    (reply,) = await _events(redis_client, "support.ticket.customer_replied")
    assert reply["body"] == "Rahmat!"
    assert reply["number"] == created["number"]
    assert reply["subject"] == "Down"
    assert len(await _events(redis_client, "support.ticket.replied")) == 1  # staff reply only


@pytest.fixture
def internal_client(tmp_path, redis_client):
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'stats.db'}",
        db_auto_create=True,
        jwt_secret=JWT_SECRET,
        internal_api_token="internal-secret",
    )
    with TestClient(create_app(settings, redis_client=redis_client)) as test_client:
        yield test_client


def test_internal_stats_counts_open_tickets(internal_client, customer_headers, staff_headers):
    def open_ticket(subject):
        return internal_client.post(
            URL,
            json={
                "subject": subject,
                "department": "billing",
                "priority": "normal",
                "body": "Question",
            },
            headers=customer_headers,
        ).json()

    first, second, third = (
        open_ticket("Ticket one"),
        open_ticket("Ticket two"),
        open_ticket("Ticket three"),
    )
    internal_client.post(
        f"{URL}/{second['id']}/messages", json={"body": "ok"}, headers=staff_headers
    )
    internal_client.patch(f"{URL}/{third['id']}", json={"status": "closed"}, headers=staff_headers)
    assert first

    assert internal_client.get("/internal/v1/stats").status_code == 403
    wrong = internal_client.get("/internal/v1/stats", headers={"X-Internal-Token": "nope"})
    assert wrong.status_code == 403
    ok = internal_client.get("/internal/v1/stats", headers={"X-Internal-Token": "internal-secret"})
    assert ok.json() == {"open_tickets": 2, "awaiting_staff": 1, "awaiting_customer": 1}


def test_internal_endpoints_are_off_without_a_token(client):
    assert client.get("/internal/v1/stats", headers={"X-Internal-Token": ""}).status_code == 403
