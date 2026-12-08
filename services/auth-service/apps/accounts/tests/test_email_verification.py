import json
from datetime import timedelta

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import EmailCode, User

from .test_auth_flow import PASSWORD

pytestmark = pytest.mark.django_db(transaction=True)


def _codes(fake_redis):
    return [
        json.loads(fields[b"payload"])["code"]
        for _, fields in fake_redis.xrange(settings.EVENTS_STREAM)
        if fields[b"type"] == b"user.email_verification_requested"
    ]


@pytest.fixture
def signed_in(api_client, fake_redis):
    response = api_client.post(
        reverse("accounts:register"),
        {"email": "vali@example.com", "password": PASSWORD},
        format="json",
    )
    assert response.status_code == 201
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['tokens']['access']}")
    return api_client


def test_registration_mails_a_six_digit_code_and_the_token_says_unverified(signed_in, fake_redis):
    [code] = _codes(fake_redis)
    assert len(code) == 6 and code.isdigit()
    token = signed_in._credentials["HTTP_AUTHORIZATION"].split()[1]
    assert AccessToken(token)["email_verified"] is False
    status = signed_in.get(reverse("accounts:email-code")).json()
    assert status["email_verified"] is False and status["resend_in"] > 0
    # only a hash is stored, and it fits the column (SQLite here does not enforce lengths)
    stored = EmailCode.objects.get().code_hash
    assert code not in stored
    assert len(stored) <= EmailCode._meta.get_field("code_hash").max_length


def test_the_right_code_verifies_the_address_and_returns_a_verified_token(signed_in, fake_redis):
    [code] = _codes(fake_redis)
    response = signed_in.post(reverse("accounts:email-verify"), {"code": code}, format="json")
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["user"]["email_verified"] is True
    assert AccessToken(body["tokens"]["access"])["email_verified"] is True
    assert User.objects.get(email="vali@example.com").email_verified
    types = [f[b"type"] for _, f in fake_redis.xrange(settings.EVENTS_STREAM)]
    assert types[-1] == b"user.email_verified"
    # a used code cannot be replayed; asking again says it is already confirmed
    assert signed_in.post(reverse("accounts:email-code")).status_code == 409


def test_wrong_codes_are_counted_and_lock_the_code(signed_in, fake_redis):
    [code] = _codes(fake_redis)
    wrong = "000000" if code != "000000" else "111111"
    url = reverse("accounts:email-verify")
    first = signed_in.post(url, {"code": wrong}, format="json")
    assert first.status_code == 400
    assert first.json()["error"]["code"] == "wrong"
    assert first.json()["error"]["details"]["attempts_left"] == settings.EMAIL_CODE_MAX_ATTEMPTS - 1
    for _ in range(settings.EMAIL_CODE_MAX_ATTEMPTS - 1):
        signed_in.post(url, {"code": wrong}, format="json")
    locked = signed_in.post(url, {"code": code}, format="json")
    assert locked.json()["error"]["code"] == "locked"
    assert not User.objects.get(email="vali@example.com").email_verified


def test_expired_code_is_refused(signed_in, fake_redis):
    [code] = _codes(fake_redis)
    EmailCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = signed_in.post(reverse("accounts:email-verify"), {"code": code}, format="json")
    assert response.json()["error"]["code"] == "expired"


def test_resend_waits_a_minute_and_replaces_the_old_code(signed_in, fake_redis):
    url = reverse("accounts:email-code")
    too_soon = signed_in.post(url)
    assert too_soon.status_code == 429
    assert too_soon.json()["error"]["code"] == "too_soon"
    assert int(too_soon["Retry-After"]) > 0

    EmailCode.objects.update(created_at=timezone.now() - timedelta(minutes=2))
    again = signed_in.post(url)
    assert again.status_code == 202
    assert again.json()["valid_minutes"] == settings.EMAIL_CODE_TTL_MINUTES
    old, new = _codes(fake_redis)
    verify = reverse("accounts:email-verify")
    if old != new:
        assert signed_in.post(verify, {"code": old}, format="json").status_code == 400
    assert signed_in.post(verify, {"code": new}, format="json").status_code == 200


def test_daily_limit(signed_in, settings):
    settings.EMAIL_CODE_DAILY_LIMIT = 1
    EmailCode.objects.update(created_at=timezone.now() - timedelta(minutes=2))
    response = signed_in.post(reverse("accounts:email-code"))
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "too_many"


def test_code_endpoints_need_a_session(api_client):
    assert api_client.post(reverse("accounts:email-code")).status_code == 401
    assert api_client.post(reverse("accounts:email-verify"), {"code": "123456"}).status_code == 401
