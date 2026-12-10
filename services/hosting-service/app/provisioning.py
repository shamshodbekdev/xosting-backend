"""Account provisioning workflow (runs after the HTTP response is sent)."""

from __future__ import annotations

import logging
import re
import secrets
import string
import uuid
from typing import Any

from . import certificates
from .db import utcnow
from .events import emit
from .ispmanager import ISPManagerError
from .models import AccountStatus, HostingAccount

logger = logging.getLogger(__name__)

_PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#%^*_-+="


def generate_password(length: int = 20) -> str:
    """Strong random password containing every character class."""
    while True:
        password = "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))
        if (
            any(c.islower() for c in password)
            and any(c.isupper() for c in password)
            and any(c.isdigit() for c in password)
            and any(not c.isalnum() for c in password)
        ):
            return password


def generate_username(domain: str) -> str:
    """ISPmanager-safe username: ``u`` + up to 10 domain chars + 4 random hex chars."""
    stem = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())[:10] or "site"
    return f"u{stem}{secrets.token_hex(2)}"


def site_aliases(account: HostingAccount) -> list[str]:
    """``www.<domain>`` plus the free address, unless the free address is the site itself."""
    if account.free_subdomain and account.free_subdomain == account.domain:
        return []
    aliases = [f"www.{account.domain}"]
    if account.free_subdomain:
        aliases.append(account.free_subdomain)
    return aliases


async def provision_account(state: Any, account_id: uuid.UUID, password: str) -> None:
    """Create the panel user and web domain, then flip the account to ``active``.

    Idempotent: "already exists" answers from ISPmanager are treated as
    success, so a retried provisioning run converges to the same state.
    """
    client = state.ispmanager
    settings = state.settings

    async with state.sessionmaker() as session:
        account = await session.get(HostingAccount, account_id)
        if account is None or account.status not in (AccountStatus.PENDING, AccountStatus.FAILED):
            return
        account.status = AccountStatus.PROVISIONING
        await session.commit()

        preset = settings.hosting_plan_presets[account.plan_code]
        try:
            try:
                await client.create_user(account.panel_username, password, preset)
            except ISPManagerError as exc:
                if not exc.already_exists:
                    raise
            try:
                await client.create_web_domain(
                    account.domain,
                    owner=account.panel_username,
                    email=f"webmaster@{account.domain}",
                    aliases=site_aliases(account),
                    php_version=settings.default_php_version,
                )
            except ISPManagerError as exc:
                if not exc.already_exists:
                    raise
        except ISPManagerError as exc:
            account.status = AccountStatus.FAILED
            account.last_error = str(exc)
            await session.commit()
            logger.error(
                "provisioning failed", extra={"account_id": str(account_id), "error": str(exc)}
            )
            await emit(
                state,
                "hosting.account.failed",
                user_id=str(account.user_id),
                payload={"account_id": str(account.id), "domain": account.domain},
            )
            return

        try:
            inodes = await client.apply_limits(account.panel_username)
            logger.info(
                "inode limit applied",
                extra={"account_id": str(account_id), "inodes": inodes},
            )
        except ISPManagerError as exc:  # xosting-inode-limits.timer applies it within 15 min
            logger.warning(
                "inode limit not applied",
                extra={"account_id": str(account_id), "error": str(exc)},
            )

        account.status = AccountStatus.ACTIVE
        account.last_error = None
        account.provisioned_at = utcnow()
        await session.commit()
        logger.info("account provisioned", extra={"account_id": str(account_id)})
        await emit(
            state,
            "hosting.account.provisioned",
            user_id=str(account.user_id),
            payload={
                "account_id": str(account.id),
                "subscription_id": str(account.subscription_id or ""),
                "domain": account.domain,
                "free_subdomain": account.free_subdomain or "",
                "panel_username": account.panel_username,
                "panel_url": client.panel_url,
                "server": account.server,
            },
        )
    # a free address points here already: its certificate is ordered right away
    await certificates.sync_certificate(state, account_id)
