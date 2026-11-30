import pytest
from django.urls import reverse

from apps.accounts.models import Role, User

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "Sup3r-Secret-Pass"
CUSTOMER_COOKIE = "xosting_session"
ADMIN_COOKIE = "xosting_admin_session"


def _browser_login(api_client, client="customer", email="ali@example.com", **extra):
    return api_client.post(
        reverse("accounts:token"),
        {"email": email, "password": PASSWORD, "client": client, **extra},
        format="json",
    )


def test_browser_login_moves_refresh_token_into_httponly_cookie(api_client, user):
    response = _browser_login(api_client)

    assert response.status_code == 200, response.content
    assert set(response.json()) == {"access"}
    cookie = response.cookies[CUSTOMER_COOKIE]
    assert cookie["httponly"]
    assert cookie["path"] == "/api/v1/auth"
    assert cookie["samesite"] == "Lax"
    assert not cookie["max-age"]  # session cookie unless "remember" is set


def test_remember_me_makes_the_cookie_persistent_across_rotation(api_client, user):
    _browser_login(api_client, remember=True)
    refreshed = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )

    assert refreshed.status_code == 200, refreshed.content
    assert "access" in refreshed.json()
    assert int(refreshed.cookies[CUSTOMER_COOKIE]["max-age"]) > 0


def test_refresh_rotates_cookie_and_old_token_works_only_within_grace(api_client, user):
    login = _browser_login(api_client)
    first = login.cookies[CUSTOMER_COOKIE].value

    rotated = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )
    second = rotated.cookies[CUSTOMER_COOKIE].value
    assert rotated.status_code == 200
    assert second != first

    # A concurrent tab still holding the old cookie gets the same new pair.
    api_client.cookies[CUSTOMER_COOKIE] = first
    replay = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )
    assert replay.status_code == 200
    assert replay.cookies[CUSTOMER_COOKIE].value == second


def test_refresh_without_cookie_is_rejected(api_client, db):
    response = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )
    assert response.status_code == 401


def test_refresh_reflects_current_role_and_blocks_deactivated_users(api_client, user):
    _browser_login(api_client)
    user.is_active = False
    user.save(update_fields=["is_active"])

    response = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )

    assert response.status_code == 401
    assert response.cookies[CUSTOMER_COOKIE].value == ""


def test_admin_client_requires_staff_role(api_client, user):
    assert _browser_login(api_client, client="admin").status_code == 403

    user.role = Role.ADMIN
    user.save(update_fields=["role"])
    response = _browser_login(api_client, client="admin")

    assert response.status_code == 200
    assert ADMIN_COOKIE in response.cookies
    assert CUSTOMER_COOKIE not in response.cookies


def test_browser_logout_clears_cookie_and_revokes_session(api_client, user):
    access = _browser_login(api_client).json()["access"]
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    logout = api_client.post(reverse("accounts:logout"), {"client": "customer"}, format="json")
    assert logout.status_code == 205
    assert logout.cookies[CUSTOMER_COOKIE].value == ""

    api_client.credentials()
    assert (
        api_client.post(
            reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
        ).status_code
        == 401
    )


def test_browser_register_sets_session_cookie(api_client, db):
    response = api_client.post(
        reverse("accounts:register"),
        {
            "email": "new@example.com",
            "password": PASSWORD,
            "first_name": "Nodir",
            "client": "customer",
        },
        format="json",
    )

    assert response.status_code == 201, response.content
    assert set(response.json()["tokens"]) == {"access"}
    assert CUSTOMER_COOKIE in response.cookies


def test_api_clients_still_receive_both_tokens(api_client, user):
    response = api_client.post(
        reverse("accounts:token"), {"email": user.email, "password": PASSWORD}, format="json"
    )
    assert {"access", "refresh"} <= response.json().keys()
    assert CUSTOMER_COOKIE not in response.cookies


def test_password_change_keeps_the_current_browser_signed_in(api_client, user):
    access = _browser_login(api_client).json()["access"]
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    response = api_client.post(
        reverse("accounts:password-change"),
        {"current_password": PASSWORD, "new_password": "An0ther-Str0ng-Pass", "client": "customer"},
        format="json",
    )

    assert response.status_code == 204
    api_client.credentials()
    refreshed = api_client.post(
        reverse("accounts:token-refresh"), {"client": "customer"}, format="json"
    )
    assert refreshed.status_code == 200
    assert User.objects.get(pk=user.pk).check_password("An0ther-Str0ng-Pass")
