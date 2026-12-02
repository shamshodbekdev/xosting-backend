"""Customer details from auth-service (``/internal/v1/users/<id>/contact``)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class LookupFailed(Exception):
    """auth-service could not be reached (retry later)."""


@dataclass(frozen=True)
class Customer:
    user_id: str
    email: str = ""
    full_name: str = ""
    phone: str = ""
    email_verified: bool | None = None
    found: bool = True


def lookup(user_id: str | None) -> Customer:
    if not user_id:
        return Customer(user_id="", found=False)
    try:
        response = requests.get(
            f"{settings.AUTH_SERVICE_URL.rstrip('/')}/internal/v1/users/{user_id}/contact",
            headers={"X-Internal-Token": settings.INTERNAL_API_TOKEN},
            timeout=settings.NOTICE_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise LookupFailed(type(exc).__name__) from None
    if response.status_code == 404:
        return Customer(user_id=user_id, found=False)
    if response.status_code != 200:
        raise LookupFailed(f"auth-service HTTP {response.status_code}")
    data = response.json()
    full_name = f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
    return Customer(
        user_id=user_id,
        email=data.get("email", ""),
        full_name=full_name,
        phone=data.get("phone", ""),
        email_verified=data.get("email_verified"),
    )
