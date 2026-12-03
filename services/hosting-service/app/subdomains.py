"""Free ``<label>.xosting.net`` addresses.

Every hosting account gets one, numbered: ``xs1.xosting.net``, ``xs2.xosting.net``... A
customer who orders hosting without a domain orders ``xs.xosting.net`` (AUTO_LABEL), gets
the next number, and it becomes the main site; a customer with a domain gets the next
number as an alias of the main site, so the site works before the domain's DNS points
here. ``xs<number>`` labels cannot be chosen by name.

Labels are short, plain and cannot imitate the platform: names of our own hosts, mail
words and anything containing "xosting" are reserved (customer sites live under the same
domain as the dashboard, so a "login-xosting.xosting.net" would be a ready phishing page).
"""

from __future__ import annotations

import re

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import AccountStatus, HostingAccount

MIN_LENGTH = 3
MAX_LENGTH = 40
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
AUTO_LABEL = "xs"  # ordering xs.<zone> means "the next numbered address"
_NUMBERED_RE = re.compile(rf"^{AUTO_LABEL}([0-9]+)$")

# names of our own hosts and services, mail words and payment brands: a customer site with
# one of them would pass for the platform itself
RESERVED = frozenset(
    (
        "abuse",
        "account",
        "accounts",
        "admin",
        "administrator",
        "api",
        "app",
        "assets",
        "auth",
        "autoconfig",
        "autodiscover",
        "backup",
        "bank",
        "billing",
        "bot",
        "cdn",
        "checkout",
        "click",
        "console",
        "cpanel",
        "dashboard",
        "dev",
        "dns",
        "docs",
        "email",
        "ftp",
        "help",
        "helpdesk",
        "host",
        "hosting",
        "hostmaster",
        "humo",
        "imap",
        "invoice",
        "isp",
        "ispmanager",
        "localhost",
        "login",
        "mail",
        "manager",
        "monitoring",
        "mx",
        "my",
        "no-reply",
        "noreply",
        "ns",
        "ns1",
        "ns2",
        "ns3",
        "ns4",
        "official",
        "panel",
        "pay",
        "payme",
        "payment",
        "payments",
        "phpmyadmin",
        "pma",
        "pop",
        "pop3",
        "portal",
        "postmaster",
        "register",
        "root",
        "secure",
        "security",
        "server",
        "sftp",
        "signin",
        "signup",
        "smtp",
        "ssh",
        "staging",
        "static",
        "status",
        "support",
        "team",
        "telegram",
        "uzcard",
        "verification",
        "verify",
        "vps",
        "webmail",
        "webmaster",
        "whm",
        "www",
    )
)


def zone_suffix(zone: str) -> str:
    return "." + zone.strip(".").lower()


def is_free_address(domain: str, zone: str) -> bool:
    """``label.<zone>`` with exactly one label in front of the zone."""
    suffix = zone_suffix(zone)
    return domain.endswith(suffix) and "." not in domain[: -len(suffix)]


def label_problem(label: str) -> str | None:
    """Why ``label`` cannot be a free address (None = it can)."""
    if len(label) < MIN_LENGTH:
        return "too_short"
    if len(label) > MAX_LENGTH or not _LABEL_RE.match(label) or "--" in label:
        return "invalid"
    if label in RESERVED or "xosting" in label or _NUMBERED_RE.match(label):
        return "reserved"
    return None


def slugify(text: str) -> str:
    """A label-safe version of ``text`` (first DNS label of a domain, a site name...)."""
    text = text.lower().split(".")[0]
    text = re.sub(r"[^a-z0-9-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text[:MAX_LENGTH].strip("-")


async def is_taken(session: AsyncSession, address: str) -> bool:
    """Held by a live account, as its free address or as its main domain."""
    holder = await session.scalar(
        select(HostingAccount.id)
        .where(
            or_(HostingAccount.free_subdomain == address, HostingAccount.domain == address),
            HostingAccount.status != AccountStatus.TERMINATED,
        )
        .limit(1)
    )
    return holder is not None


async def next_numbered(session: AsyncSession, zone: str) -> str:
    """The next ``xs<N>.<zone>``: one above the highest number any account holds."""
    suffix = zone_suffix(zone)
    pattern = f"{AUTO_LABEL}%{suffix}"
    rows = await session.execute(
        select(HostingAccount.free_subdomain, HostingAccount.domain).where(
            or_(
                HostingAccount.free_subdomain.like(pattern),
                HostingAccount.domain.like(pattern),
            )
        )
    )
    highest = 0
    for row in rows:
        for address in row:
            label = address[: -len(suffix)] if address and address.endswith(suffix) else ""
            if match := _NUMBERED_RE.match(label):
                highest = max(highest, int(match.group(1)))
    number = highest + 1
    while await is_taken(session, f"{AUTO_LABEL}{number}{suffix}"):
        number += 1
    return f"{AUTO_LABEL}{number}{suffix}"


async def suggest(session: AsyncSession, seed: str, zone: str) -> str:
    """The free address given with an order: always the next numbered one."""
    del seed  # addresses are numbered, not derived from the customer's domain
    return await next_numbered(session, zone)


class AddressError(ValueError):
    """The ordered address cannot be hosted; ``reason`` is a label_problem() code or "taken"."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def addresses_for(
    session: AsyncSession, domain: str, zone: str, *, replace_taken: bool
) -> tuple[str, str]:
    """(main domain, free address) for a new account ordered for ``domain``.

    ``domain`` may be the customer's own domain (the free address is derived from it) or a
    free address (it is both). A taken free address raises, or with ``replace_taken`` gets
    the nearest available one: an order that was paid for must not fail on a name someone
    took between the availability check and the payment.
    """
    suffix = zone_suffix(zone)
    if domain == f"{AUTO_LABEL}{suffix}":
        domain = await next_numbered(session, zone)
        return domain, domain
    if is_free_address(domain, zone):
        label = domain[: -len(suffix)]
        if problem := label_problem(label):
            raise AddressError(problem)
        if await is_taken(session, domain):
            if not replace_taken:
                raise AddressError("taken")
            domain = await suggest(session, label, zone)
        return domain, domain
    if domain == zone.strip(".").lower() or domain.endswith(suffix):
        raise AddressError("reserved")  # the platform's own names: xosting.net, a.b.xosting.net
    return domain, await suggest(session, domain, zone)
