"""Account state changes shared by the HTTP API and the billing event consumer."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .db import utcnow
from .events import emit
from .ispmanager import ISPManagerClient, ISPManagerError
from .models import AccountStatus, HostingAccount

logger = logging.getLogger(__name__)

# target status -> statuses it may be reached from
ALLOWED_FROM: dict[AccountStatus, set[AccountStatus]] = {
    AccountStatus.SUSPENDED: {AccountStatus.ACTIVE},
    AccountStatus.ACTIVE: {AccountStatus.SUSPENDED},
    AccountStatus.TERMINATED: {AccountStatus.ACTIVE, AccountStatus.SUSPENDED, AccountStatus.FAILED},
}
ACTION = {
    AccountStatus.SUSPENDED: "suspend",
    AccountStatus.ACTIVE: "resume",
    AccountStatus.TERMINATED: "terminate",
}


class InvalidTransition(Exception):
    pass


async def release_mysql(client: ISPManagerClient, username: str) -> None:
    """Best effort before ``user.delete``: free the account's MySQL connections.

    While MySQL Governor holds an account's queries in the account's LVE, ISPmanager's
    ``user.delete`` blocks until they finish, our call times out and the panel deletes
    the account later while we still show it as active. A failure here (for example a
    panel without the xosting.net plugin) is logged, and the delete is still attempted.
    """
    try:
        result = await client.release_mysql(username)
    except ISPManagerError as exc:
        logger.warning(
            "could not release MySQL connections before terminate",
            extra={"panel_username": username, "detail": str(exc)},
        )
        return
    logger.info(
        "released MySQL connections before terminate",
        extra={"panel_username": username, **result},
    )


async def transition(
    state: Any, session: AsyncSession, account: HostingAccount, target: AccountStatus
) -> HostingAccount:
    """Suspend, resume or terminate on the panel, then record and announce it.

    Raises ``InvalidTransition`` (nothing changed) or ``ISPManagerError``.
    """
    if account.status not in ALLOWED_FROM[target]:
        raise InvalidTransition(f"Cannot {ACTION[target]} a {account.status} account.")
    client: ISPManagerClient = state.ispmanager
    if target == AccountStatus.TERMINATED:
        await release_mysql(client, account.panel_username)
        try:
            await client.clear_limits(account.panel_username)
        except ISPManagerError as exc:  # xosting-inode-limits.timer clears it within 15 min
            logger.warning(
                "could not clear the inode limit before terminate",
                extra={"panel_username": account.panel_username, "detail": str(exc)},
            )
    operation = {
        AccountStatus.SUSPENDED: client.suspend_user,
        AccountStatus.ACTIVE: client.resume_user,
        AccountStatus.TERMINATED: client.delete_user,
    }[target]
    await operation(account.panel_username)

    account.status = target
    account.suspended_at = utcnow() if target == AccountStatus.SUSPENDED else None
    if target == AccountStatus.TERMINATED:
        account.free_subdomain = None  # the panel site is gone: the name can be ordered again
    await session.commit()
    await emit(
        state,
        f"hosting.account.{target.value}",
        user_id=str(account.user_id),
        payload={
            "account_id": str(account.id),
            "domain": account.domain,
            "subscription_id": str(account.subscription_id) if account.subscription_id else "",
        },
    )
    return account
