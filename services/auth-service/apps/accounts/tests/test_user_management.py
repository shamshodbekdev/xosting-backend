import pytest
from django.urls import reverse

from apps.accounts.models import Role, User
from apps.accounts.serializers import issue_tokens

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "Sup3r-Secret-Pass"
USERS = "/api/v1/auth/users"


def _as(api_client, user):
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return api_client


@pytest.fixture
def admin(db):
    return User.objects.create_superuser(email="root@xosting.net", password=PASSWORD)


@pytest.fixture
def staff(db):
    return User.objects.create_user(email="ops@xosting.net", password=PASSWORD, role=Role.STAFF)


def test_customers_cannot_manage_users(api_client, user):
    assert _as(api_client, user).get(USERS).status_code == 403


def test_staff_lists_and_searches_users(api_client, staff, user):
    client = _as(api_client, staff)

    everyone = client.get(USERS).json()
    assert everyone["count"] == 2
    customers = client.get(USERS, {"role": "customer", "search": "ali@"}).json()
    assert [u["email"] for u in customers["results"]] == [user.email]


def test_staff_creates_customer_without_password(api_client, staff):
    response = _as(api_client, staff).post(
        USERS,
        {"email": "New@Example.com", "first_name": "Aziz", "phone": "+998 90 000 00 00"},
        format="json",
    )

    assert response.status_code == 201, response.content
    created = User.objects.get(email="new@example.com")
    assert created.role == Role.CUSTOMER
    assert not created.has_usable_password()


def test_only_admins_manage_staff_accounts(api_client, staff, admin):
    attempt = _as(api_client, staff).post(
        USERS, {"email": "boss@example.com", "role": "admin"}, format="json"
    )
    assert attempt.status_code == 403

    created = _as(api_client, admin).post(
        USERS, {"email": "boss@example.com", "role": "staff", "password": PASSWORD}, format="json"
    )
    assert created.status_code == 201
    assert User.objects.get(email="boss@example.com").is_staff


def test_suspending_a_user_revokes_their_sessions(api_client, staff, user):
    tokens = issue_tokens(user)
    response = _as(api_client, staff).patch(
        f"{USERS}/{user.id}", {"is_active": False}, format="json"
    )

    assert response.status_code == 200
    api_client.credentials()
    refresh = api_client.post(reverse("accounts:token-refresh"), {"refresh": tokens["refresh"]})
    assert refresh.status_code == 401


def test_delete_is_soft_and_hides_the_user(api_client, staff, user):
    client = _as(api_client, staff)

    assert client.delete(f"{USERS}/{user.id}").status_code == 204
    user.refresh_from_db()
    assert user.deleted_at is not None and not user.is_active
    assert client.get(f"{USERS}/{user.id}").status_code == 404


def test_users_cannot_suspend_or_delete_themselves(api_client, admin):
    client = _as(api_client, admin)

    assert (
        client.patch(f"{USERS}/{admin.id}", {"is_active": False}, format="json").status_code == 403
    )
    assert client.delete(f"{USERS}/{admin.id}").status_code == 403
