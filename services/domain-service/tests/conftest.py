import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from fakeredis import aioredis as fake_aioredis
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.rdap import RDAPClient
from app.registrar_api import RegistrarAPI

from .fake_registrar import FakeRegistrar

JWT_SECRET = "test-jwt-secret-with-at-least-32-bytes!!"
REGISTERED = {"google.com", "taken.uz"}


def make_token(user_id: str, role: str = "customer") -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": user_id,
            "token_type": "access",
            "role": role,
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "iss": "xosting-auth",
            "aud": "xosting-api",
        },
        JWT_SECRET,
        algorithm="HS256",
    )


@pytest.fixture
def rdap_calls() -> list[str]:
    return []


@pytest.fixture
def registry() -> FakeRegistrar:
    return FakeRegistrar(taken={"google.com", "taken.com"}, premium={"best.ai"})


@pytest.fixture
def registrar_api(registry) -> RegistrarAPI:
    return RegistrarAPI(
        "https://registrar.test/api/v1",
        "key",
        "secret",
        operation_header="x-operation-id",
        transport=httpx.MockTransport(registry.handle),
        page_delay=0,
    )


@pytest.fixture
def client(tmp_path, rdap_calls, registrar_api) -> Iterator[TestClient]:
    def rdap_handler(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        rdap_calls.append(name)
        if name.startswith("timeout."):
            raise httpx.ConnectTimeout("boom")
        return httpx.Response(200 if name in REGISTERED else 404, json={})

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        db_auto_create=True,
        jwt_secret=JWT_SECRET,
    )
    app = create_app(
        settings,
        redis_client=fake_aioredis.FakeRedis(),
        rdap=RDAPClient("https://rdap.test", transport=httpx.MockTransport(rdap_handler)),
        registrar_api=registrar_api,
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def customer_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(str(uuid.uuid4()))}"}


@pytest.fixture
def staff_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(str(uuid.uuid4()), 'staff')}"}


@pytest.fixture(autouse=True)
def hand_sold_zone(monkeypatch):
    """Tests use .uz as an example of a zone staff sells by hand (production sells none)."""
    from decimal import Decimal

    from app import catalog, pricing

    monkeypatch.setattr(pricing, "MANUAL_ZONES", {"uz": Decimal("60000")})
    monkeypatch.setattr(catalog, "MANUAL_ZONES", pricing.MANUAL_ZONES)
    monkeypatch.setenv(
        "TLD_PRICES",
        '{"uz": "60000", "com": "165000", "net": "185000", "org": "175000", "io": "520000"}',
    )
