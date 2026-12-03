"""Moving a hosting account to another plan (upgrade or downgrade).

billing-service owns the money side (proration, invoices, credits). Before a change it
asks ``fit`` (internal API) whether the account's current usage fits the new plan; a
downgrade that would leave the account over a limit is refused there with the list of
problems. Once billing has switched the subscription it publishes
``subscription.plan_changed`` and ``apply_plan`` moves the panel account: ISPmanager
preset with all its limits (disk quota, sites, mail, databases, CloudLinux LVE), then
the inode limit (xosting.net plugin).
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .events import emit
from .ispmanager import ISPManagerError
from .models import AccountStatus, HostingAccount

logger = logging.getLogger(__name__)

# usage key -> preset limit, in the order problems are reported
LIMITS = {
    "disk_mb": "limit_quota",
    "sites": "limit_webdomains",
    "domains": "limit_domains",
    "mail_domains": "limit_emaildomains",
    "mailboxes": "limit_emails",
    "databases": "limit_db",
    "ftp_users": "limit_ftp_users",
}


class PlanError(Exception):
    """The plan cannot be changed (unknown plan, account not active)."""


@dataclass(frozen=True)
class Problem:
    resource: str  # key of LIMITS
    used: int
    limit: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def preset_for(state: Any, plan_code: str) -> str:
    preset = state.settings.hosting_plan_presets.get(plan_code)
    if not preset:
        raise PlanError(f"Plan {plan_code} is not a hosting plan.")
    return preset


async def fit(state: Any, account: HostingAccount, plan_code: str) -> list[Problem]:
    """What the account uses beyond the new plan's limits (empty: it fits)."""
    if account.status != AccountStatus.ACTIVE:
        raise PlanError(f"The hosting account is {account.status}.")
    client = state.ispmanager
    limits = await client.preset_limits(preset_for(state, plan_code))
    used = await client.usage(account.panel_username)
    problems = []
    for resource, key in LIMITS.items():
        raw = (limits.get(key) or "").strip()
        if not raw:  # unlimited
            continue
        limit = int(float(raw))
        if used.get(resource, 0) > limit:
            problems.append(Problem(resource, used[resource], limit))
    return problems


async def apply_plan(
    state: Any, session: AsyncSession, account: HostingAccount, plan_code: str
) -> HostingAccount:
    """Put the panel account on the plan's preset. Idempotent (safe to repeat)."""
    preset = preset_for(state, plan_code)
    client = state.ispmanager
    await client.change_preset(account.panel_username, preset)
    try:
        await client.apply_limits(account.panel_username)
    except ISPManagerError as exc:  # xosting-inode-limits.timer applies it within 15 min
        logger.warning(
            "inode limit not applied after plan change",
            extra={"account_id": str(account.id), "detail": str(exc)},
        )
    previous = account.plan_code
    account.plan_code = plan_code
    await session.commit()
    if previous != plan_code:
        logger.info(
            "hosting plan changed",
            extra={"account_id": str(account.id), "from": previous, "to": plan_code},
        )
        await emit(
            state,
            "hosting.account.plan_changed",
            user_id=str(account.user_id),
            payload={
                "account_id": str(account.id),
                "domain": account.domain,
                "from_plan": previous,
                "plan_code": plan_code,
            },
        )
    return account
