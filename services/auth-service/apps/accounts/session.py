"""Browser sessions: the refresh token lives in an HttpOnly cookie.

API clients (CLI, mobile, other services) keep receiving both tokens in the
response body. Browser front-ends send ``"client": "customer" | "admin"`` with
credential requests; for them the refresh token is moved out of the body into
an ``HttpOnly`` cookie scoped to the auth endpoints, so page scripts can never
read it. Each client gets its own cookie, which keeps a staff session in the
admin panel separate from a customer session in the dashboard.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.http import HttpRequest
from rest_framework.response import Response

#: Claim on the refresh token recording whether the user asked to be remembered.
#: Rotation keeps custom claims, so the choice survives every refresh.
REMEMBER_CLAIM = "remember"


@dataclass(frozen=True)
class BrowserClient:
    name: str
    cookie_name: str
    #: Roles allowed to open a session for this client (``None`` = any role).
    allowed_roles: tuple[str, ...] | None = None


CLIENTS: dict[str, BrowserClient] = {
    "customer": BrowserClient("customer", "xosting_session"),
    "admin": BrowserClient("admin", "xosting_admin_session", allowed_roles=("staff", "admin")),
}


def client_from_request(request: HttpRequest) -> BrowserClient | None:
    """Return the browser client named in the request body, if any."""
    data = getattr(request, "data", None)
    name = data.get("client") if hasattr(data, "get") else None
    return CLIENTS.get(name) if isinstance(name, str) else None


def wants_remember(request: HttpRequest) -> bool:
    value = request.data.get("remember", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def set_refresh_cookie(
    response: Response, client: BrowserClient, refresh: str, *, remember: bool
) -> None:
    """Store ``refresh`` in the client's cookie and drop it from the response body."""
    max_age = (
        int(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].total_seconds()) if remember else None
    )
    response.set_cookie(
        client.cookie_name,
        refresh,
        max_age=max_age,
        path=settings.AUTH_COOKIE_PATH,
        domain=settings.AUTH_COOKIE_DOMAIN,
        secure=settings.AUTH_COOKIE_SECURE,
        httponly=True,
        samesite=settings.AUTH_COOKIE_SAMESITE,
    )
    if isinstance(response.data, dict):
        response.data.pop("refresh", None)
        tokens = response.data.get("tokens")
        if isinstance(tokens, dict):
            tokens.pop("refresh", None)


def clear_refresh_cookie(response: Response, client: BrowserClient) -> None:
    response.delete_cookie(
        client.cookie_name,
        path=settings.AUTH_COOKIE_PATH,
        domain=settings.AUTH_COOKIE_DOMAIN,
        samesite=settings.AUTH_COOKIE_SAMESITE,
    )


def refresh_from_cookie(request: HttpRequest, client: BrowserClient) -> str | None:
    return request.COOKIES.get(client.cookie_name) or None
