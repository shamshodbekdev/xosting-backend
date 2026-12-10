"""Let's Encrypt certificates for customer sites.

Every account's main site is created with HTTPS on a self-signed stand-in. A certificate
is ordered for the site's names that point at this server: a free ``<label>.xosting.net``
does from the start (wildcard DNS), a customer's own domain once its DNS is changed. A
background check (every ``certificates_check_seconds``) follows the order, orders again
when more names point here, and turns on the HTTP -> HTTPS redirect once every name of
the site is covered. ISPmanager renews the certificates itself.

Let's Encrypt issues at most five certificates for the same names a week, so an order
is never placed while one for the site is still in progress (ISPmanager retries on its
own, sometimes hours later), and a certificate already issued for the names is put back
on the site instead of ordering another. A failed order is retried after RETRY_FAILED:
Let's Encrypt also limits failed validations.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from .db import utcnow
from .ispmanager import ISPManagerError
from .models import AccountStatus, HostingAccount

logger = logging.getLogger(__name__)

RETRY_FAILED = timedelta(hours=6)
PENDING_TIMEOUT = timedelta(hours=24)
DNS_TIMEOUT = 5.0


def site_names(account: HostingAccount) -> list[str]:
    """The main site's names: the domain, its www and the free address (no www for it)."""
    if account.free_subdomain and account.free_subdomain == account.domain:
        return [account.domain]
    names = [account.domain, f"www.{account.domain}"]
    if account.free_subdomain:
        names.append(account.free_subdomain)
    return names


async def points_here(name: str, server_ip: str) -> bool:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(name, None, family=socket.AF_INET, type=socket.SOCK_STREAM),
            DNS_TIMEOUT,
        )
    except (OSError, TimeoutError):
        return False
    return any(info[4][0] == server_ip for info in infos)


def _age(moment: datetime | None) -> timedelta:
    if moment is None:
        return timedelta.max
    if moment.tzinfo is None:  # SQLite drops the zone
        moment = moment.replace(tzinfo=UTC)
    return utcnow() - moment


async def sync_certificate(state: Any, account_id: uuid.UUID) -> None:
    """Bring one account's certificate up to date. Never raises on panel errors."""
    settings = state.settings
    if not settings.hosting_server_ip:
        return
    client = state.ispmanager
    async with state.sessionmaker() as session:
        account = await session.get(HostingAccount, account_id)
        if account is None or account.status != AccountStatus.ACTIVE:
            return
        owner, site = account.panel_username, account.domain
        names = site_names(account)
        covered = set((account.ssl_names or "").split())
        log = {"account_id": str(account_id), "site": site}
        try:
            if account.ssl_state == "pending":
                result = await client.certificate_state(owner, account.ssl_cert or "")
                if result == "processing" and _age(account.ssl_updated_at) < PENDING_TIMEOUT:
                    return
                account.ssl_state = "issued" if result == "issued" else "failed"
                account.ssl_updated_at = utcnow()
                await session.commit()
                if account.ssl_state == "failed":
                    logger.warning("certificate not issued", extra={**log, "names": names})
                else:
                    logger.info("certificate issued", extra={**log, "names": sorted(covered)})
                    if covered >= set(names):
                        await client.redirect_to_https(owner, site)
                    return

            here = [n for n in names if await points_here(n, settings.hosting_server_ip)]
            if not here or (account.ssl_state == "issued" and set(here) <= covered):
                return
            existing = await client.issued_certificate(owner, here)
            if existing:
                await client.use_certificate(owner, site, existing)
                account.ssl_cert, account.ssl_names = existing, " ".join(here)
                account.ssl_state = "issued"
                account.ssl_updated_at = utcnow()
                await session.commit()
                logger.info("certificate reused", extra={**log, "names": here, "cert": existing})
                if set(here) >= set(names):
                    await client.redirect_to_https(owner, site)
                return
            if account.ssl_state == "failed" and _age(account.ssl_updated_at) < RETRY_FAILED:
                return
            account.ssl_cert = await client.issue_certificate(
                owner, site, here, email=f"webmaster@{site}"
            )
            account.ssl_names = " ".join(here)
            account.ssl_state = "pending"
            account.ssl_updated_at = utcnow()
            await session.commit()
            logger.info("certificate ordered", extra={**log, "names": here})
        except ISPManagerError as exc:
            logger.warning("certificate check failed", extra={**log, "error": str(exc)})


async def run(state: Any) -> None:
    """Check every active account's certificate, forever."""
    interval = state.settings.certificates_check_seconds
    while True:
        try:
            async with state.sessionmaker() as session:
                ids = list(
                    await session.scalars(
                        select(HostingAccount.id).where(
                            HostingAccount.status == AccountStatus.ACTIVE
                        )
                    )
                )
            for account_id in ids:
                await sync_certificate(state, account_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("certificate check error")
        await asyncio.sleep(interval)
