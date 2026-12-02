"""Events feeding the business Telegram notifications."""

import json
from datetime import timedelta

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.accounts.serializers import issue_tokens

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "Sup3r-Secret-Pass"


def _events(fake_redis, event_type: str) -> list[dict]:
    out = []
    for _, fields in fake_redis.xrange(settings.EVENTS_STREAM):
        if fields[b"type"].decode() == event_type:
            out.append(json.loads(fields[b"payload"]))
    return out


def test_registration_event_carries_the_details_staff_need(api_client, fake_redis):
    response = api_client.post(
        reverse("accounts:register"),
        {
            "email": "Vali@Example.com",
            "password": PASSWORD,
            "first_name": "Vali",
            "last_name": "Karimov",
            "phone": "+998901234567",
        },
        format="json",
    )
    assert response.status_code == 201, response.content

    (payload,) = _events(fake_redis, "user.registered")
    assert payload["email"] == "vali@example.com"
    assert payload["first_name"] == "Vali"
    assert payload["last_name"] == "Karimov"
    assert payload["phone"] == "+998901234567"
    assert payload["email_verified"] is False
    assert payload["registered_at"]


def test_admin_browser_login_reports_ip_but_customer_login_does_not(api_client, fake_redis, user):
    admin = User.objects.create_user(email="boss@xosting.net", password=PASSWORD, role=Role.ADMIN)
    fake_redis.delete(settings.EVENTS_STREAM)

    api_client.post(
        reverse("accounts:token"),
        {"email": user.email, "password": "Sup3r-Secret-Pass", "client": "customer"},
        format="json",
    )
    response = api_client.post(
        reverse("accounts:token"),
        {"email": admin.email, "password": PASSWORD, "client": "admin"},
        format="json",
        HTTP_X_REAL_IP="203.0.113.7",
        HTTP_USER_AGENT="Firefox",
    )
    assert response.status_code == 200, response.content

    (payload,) = _events(fake_redis, "staff.logged_in")
    assert payload == {
        "email": "boss@xosting.net",
        "full_name": "",
        "role": "admin",
        "ip": "203.0.113.7",
        "user_agent": "Firefox",
        "client": "admin",
    }


def test_api_login_of_staff_is_reported_and_bad_ip_header_falls_back(api_client, fake_redis):
    User.objects.create_user(email="ops@xosting.net", password=PASSWORD, role=Role.STAFF)
    response = api_client.post(
        reverse("accounts:token"),
        {"email": "ops@xosting.net", "password": PASSWORD},
        format="json",
        HTTP_X_REAL_IP="not-an-ip",
    )
    assert response.status_code == 200

    (payload,) = _events(fake_redis, "staff.logged_in")
    assert payload["client"] == "api"
    assert payload["ip"] == "127.0.0.1"  # the test client's socket address


def test_failed_staff_login_is_not_reported(api_client, fake_redis):
    User.objects.create_user(email="ops@xosting.net", password=PASSWORD, role=Role.STAFF)
    api_client.post(
        reverse("accounts:token"), {"email": "ops@xosting.net", "password": "wrong"}, format="json"
    )
    assert _events(fake_redis, "staff.logged_in") == []


def test_new_staff_accounts_and_promotions_are_reported(api_client, fake_redis, user):
    admin = User.objects.create_superuser(email="root@xosting.net", password=PASSWORD)
    (cli,) = _events(fake_redis, "staff.created")
    assert cli["actor_email"] == "createsuperuser"
    fake_redis.delete(settings.EVENTS_STREAM)

    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(admin)['access']}")
    created = api_client.post(
        "/api/v1/auth/users",
        {"email": "new@xosting.net", "first_name": "Aziz", "role": "staff"},
        format="json",
    )
    assert created.status_code == 201, created.content
    api_client.post(
        "/api/v1/auth/users", {"email": "cust@example.com", "role": "customer"}, format="json"
    )
    promoted = api_client.patch(f"/api/v1/auth/users/{user.id}", {"role": "admin"}, format="json")
    assert promoted.status_code == 200, promoted.content
    # editing an existing staff member again is not a "new admin"
    api_client.patch(f"/api/v1/auth/users/{user.id}", {"first_name": "X"}, format="json")

    events = _events(fake_redis, "staff.created")
    assert [(e["email"], e["role"], e["promoted"]) for e in events] == [
        ("new@xosting.net", "staff", False),
        ("ali@example.com", "admin", True),
    ]
    assert {e["actor_email"] for e in events} == {"root@xosting.net"}


def test_internal_stats_counts_customer_signups_in_the_window(api_client, user):
    User.objects.create_user(email="ops@xosting.net", password=PASSWORD, role=Role.STAFF)
    old = User.objects.create_user(email="old@example.com", password=PASSWORD)
    User.objects.filter(pk=old.pk).update(date_joined=timezone.now() - timedelta(days=3))
    url = reverse("internal:stats")
    now = timezone.now()
    params = {
        "since": (now - timedelta(days=1)).isoformat(),
        "until": (now + timedelta(minutes=1)).isoformat(),
    }

    assert api_client.get(url, params).status_code == 403
    response = api_client.get(url, params, HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
    assert response.status_code == 200
    assert response.json() == {
        "registrations": 1,
        "registrations_verified": 0,
        "customers_total": 2,
    }
    bad = api_client.get(url, {"since": "x"}, HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
    assert bad.status_code == 400
