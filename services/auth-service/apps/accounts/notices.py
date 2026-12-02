"""Event payloads for the business notifications (billing-service ``notices`` app)."""

from __future__ import annotations

import ipaddress

from apps.core.events import publish_event

from .models import Role, User

STAFF_ROLES = (Role.STAFF, Role.ADMIN)


def registration_payload(user: User, *, by_staff: bool = False) -> dict:
    payload = {
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone,
        "email_verified": user.email_verified,
        "registered_at": user.date_joined.isoformat(),
    }
    if by_staff:
        payload["by_staff"] = True
    return payload


def client_ip(request) -> str:
    """The caller's address. The API gateway overwrites X-Real-IP with the client IP
    it resolved from trusted proxies; anything else falls back to the socket peer."""
    for value in (request.headers.get("X-Real-IP", ""), request.META.get("REMOTE_ADDR", "")):
        value = value.strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            continue
    return ""


def announce_staff_login(request, user: User, *, client: str) -> None:
    """Staff and admin sign-ins feed the "admin login from a new IP" notice."""
    if user.role not in STAFF_ROLES:
        return
    publish_event(
        "staff.logged_in",
        user_id=str(user.id),
        payload={
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "ip": client_ip(request),
            "user_agent": request.headers.get("User-Agent", "")[:300],
            "client": client,
        },
    )


def announce_staff_account(user: User, actor: User, *, promoted: bool) -> None:
    publish_event(
        "staff.created",
        user_id=str(user.id),
        payload={
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "promoted": promoted,
            "actor_id": str(actor.id),
            "actor_email": actor.email,
        },
    )
