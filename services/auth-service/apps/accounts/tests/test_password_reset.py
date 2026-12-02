import json
import re

import pytest
from django.conf import settings
from django.urls import reverse

from .test_auth_flow import PASSWORD, _login

pytestmark = pytest.mark.django_db(transaction=True)


def _reset_events(fake_redis):
    return [
        json.loads(fields[b"payload"])
        for _, fields in fake_redis.xrange(settings.EVENTS_STREAM)
        if fields[b"type"] == b"user.password_reset_requested"
    ]


def _link(fake_redis):
    [payload] = _reset_events(fake_redis)
    match = re.search(r"\?uid=([^&]+)&token=(.+)$", payload["reset_url"])
    return match.group(1), match.group(2)


def test_reset_sends_a_link_only_for_existing_accounts(api_client, user, fake_redis):
    url = reverse("accounts:password-reset")
    assert api_client.post(url, {"email": "nobody@example.com"}).status_code == 204
    assert _reset_events(fake_redis) == []

    assert api_client.post(url, {"email": "ALI@example.com"}).status_code == 204
    [payload] = _reset_events(fake_redis)
    assert payload["reset_url"].startswith(settings.PASSWORD_RESET_URL + "?uid=")
    assert payload["valid_minutes"] == 60


def test_reset_confirm_sets_the_password_once_and_signs_out_everywhere(
    api_client, user, fake_redis
):
    old_session = _login(api_client).json()
    api_client.post(reverse("accounts:password-reset"), {"email": user.email})
    uid, token = _link(fake_redis)
    confirm = reverse("accounts:password-reset-confirm")

    response = api_client.post(
        confirm, {"uid": uid, "token": token, "new_password": "Br4nd-New-Passw0rd"}
    )

    assert response.status_code == 204
    assert _login(api_client, password="Br4nd-New-Passw0rd").status_code == 200
    assert _login(api_client, password=PASSWORD).status_code == 401
    refresh = api_client.post(
        reverse("accounts:token-refresh"), {"refresh": old_session["refresh"]}
    )
    assert refresh.status_code == 401
    # the link works only once
    again = api_client.post(
        confirm, {"uid": uid, "token": token, "new_password": "Th1rd-Passw0rd!"}
    )
    assert again.status_code == 400


@pytest.mark.parametrize(("uid", "token"), [("bm9wZQ", "x-y"), ("!!", "abc"), (None, "abc")])
def test_reset_confirm_rejects_bad_links(api_client, user, fake_redis, uid, token):
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uid = uid or urlsafe_base64_encode(force_bytes(user.pk))
    response = api_client.post(
        reverse("accounts:password-reset-confirm"),
        {"uid": uid, "token": token, "new_password": "Br4nd-New-Passw0rd"},
    )
    assert response.status_code == 400


def test_reset_confirm_enforces_password_rules(api_client, user, fake_redis):
    api_client.post(reverse("accounts:password-reset"), {"email": user.email})
    uid, token = _link(fake_redis)
    response = api_client.post(
        reverse("accounts:password-reset-confirm"),
        {"uid": uid, "token": token, "new_password": "123"},
    )
    assert response.status_code == 400
    assert _login(api_client, password=PASSWORD).status_code == 200
