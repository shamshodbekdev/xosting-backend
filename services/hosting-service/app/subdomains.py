"""Free ``<label>.xosting.net`` addresses.

Every hosting account gets one. A customer without a domain orders hosting on the free
address itself (it becomes the main site); a customer with a domain gets it as an alias of
the main site, so the site works before the domain's DNS points here.

Labels are short, plain and cannot imitate the platform: names of our own hosts, mail
words and anything containing "xosting" are reserved (customer sites live under the same
domain as the dashboard, so a "login-xosting.xosting.net" would be a ready phishing page).
"""

from __future__ import annotations

import re
import secrets

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import AccountStatus, HostingAccount

MIN_LENGTH = 3
MAX_LENGTH = 40
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")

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
    if label in RESERVED or "xosting" in label:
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


async def suggest(session: AsyncSession, seed: str, zone: str) -> str:
    """A free address derived from ``seed`` (``example.uz`` -> ``example.<zone>``).

    Tries the plain name, then the name with the domain's zone (``example-uz``), then
    numbered variants, and finally a random one: it always returns an address.
    """
    suffix = zone_suffix(zone)
    parts = seed.lower().split(".")
    base = slugify(parts[0])
    if label_problem(base) == "too_short":
        base = f"{base}-site" if base else "site"
    if label_problem(base) == "reserved":
        base = f"{base.replace('xosting', 'x')}-site".strip("-")
    candidates = [base]
    if len(parts) > 1:
        candidates.append(slugify(f"{parts[0]}-{parts[-1]}"))
    candidates += [f"{base[: MAX_LENGTH - 3]}-{n}" for n in range(2, 10)]
    for label in candidates:
        if label_problem(label) is None and not await is_taken(session, label + suffix):
            return label + suffix
    while True:
        label = f"site-{secrets.token_hex(3)}"
        if not await is_taken(session, label + suffix):
            return label + suffix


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
