"""Billing events -> hosting accounts.

billing-service publishes the subscription lifecycle on the shared Redis stream; this
consumer turns hosting subscriptions into panel accounts:

    subscription.activated   (service_type hosting)  create + provision the account
    subscription.suspended                           suspend it (unpaid renewal)
    subscription.reactivated                         resume it (renewal paid)
    subscription.expired                             terminate it (cancelled, period over)
    subscription.plan_changed                        move it to the new plan's preset

Delivery is at-least-once (consumer group ``hosting-service``), so every handler is
idempotent. A handler that fails on a temporary error (panel down) leaves the event
pending and it is retried; after MAX_ATTEMPTS it is acknowledged and logged so one bad
event cannot block the stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from . import lifecycle, plans
from .events import emit
from .ispmanager import ISPManagerError
from .models import AccountStatus, HostingAccount
from .provisioning import generate_password, generate_username, provision_account
from .schemas import AccountCreate
from .subdomains import AddressError, addresses_for, is_free_address

logger = logging.getLogger(__name__)

GROUP = "hosting-service"
MAX_ATTEMPTS = 5
RETRY_SECONDS = 15
BLOCK_MS = 2000  # below redis-py's default 5 s socket timeout
CLAIM_IDLE_MS = 300_000  # take over events a dead consumer (old pod/process) left pending

LIFECYCLE = {
    "subscription.suspended": AccountStatus.SUSPENDED,
    "subscription.reactivated": AccountStatus.ACTIVE,
    "subscription.expired": AccountStatus.TERMINATED,
}


class PermanentError(Exception):
    """The event can never be handled (bad data): acknowledge it and log."""


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class BillingEventConsumer:
    def __init__(self, state: Any, name: str | None = None) -> None:
        self.state = state
        self.stream = state.settings.events_stream
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.attempts: dict[str, int] = {}

    # ------------------------------------------------------------------ stream
    async def ensure_group(self) -> None:
        try:
            # "$": a new group starts at the end; earlier events were never ours to handle.
            await self.state.redis.xgroup_create(self.stream, GROUP, id="$", mkstream=True)
        except Exception as exc:  # BUSYGROUP: already exists
            if "BUSYGROUP" not in str(exc):
                raise

    async def poll(self, block_ms: int | None = BLOCK_MS) -> int:
        """Handle this consumer's pending events, then new ones. Returns how many were handled."""
        redis = self.state.redis
        handled = 0
        await redis.xautoclaim(self.stream, GROUP, self.name, CLAIM_IDLE_MS, "0-0", count=50)
        for start, block in (("0", None), (">", block_ms)):
            kwargs = {"count": 50}
            if block is not None:
                kwargs["block"] = block
            batches = await redis.xreadgroup(GROUP, self.name, {self.stream: start}, **kwargs)
            for _stream, entries in batches or []:
                for entry_id, fields in entries:
                    if not fields:  # pending entry trimmed from the stream
                        await redis.xack(self.stream, GROUP, entry_id)
                        continue
                    handled += await self._deliver(_text(entry_id), fields)
        return handled

    async def run(self) -> None:
        await self.ensure_group()
        logger.info("billing event consumer started", extra={"consumer": self.name})
        while True:
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("billing event consumer error")
                await asyncio.sleep(RETRY_SECONDS)

    async def _deliver(self, entry_id: str, fields: dict) -> int:
        event = {_text(k): _text(v) for k, v in fields.items()}
        try:
            await self.handle(event)
        except PermanentError as exc:
            logger.error(
                "billing event rejected",
                extra={
                    "event_type": event.get("type"),
                    "event_id": event.get("id"),
                    "error": str(exc),
                },
            )
        except Exception as exc:
            attempts = self.attempts.get(entry_id, 0) + 1
            self.attempts[entry_id] = attempts
            logger.warning(
                "billing event failed",
                extra={
                    "event_type": event.get("type"),
                    "event_id": event.get("id"),
                    "attempt": attempts,
                    "error": str(exc),
                },
            )
            if attempts < MAX_ATTEMPTS:
                await asyncio.sleep(min(RETRY_SECONDS, 2**attempts))
                return 0
            logger.error(
                "billing event dropped after retries",
                extra={"event_type": event.get("type"), "event_id": event.get("id")},
            )
        self.attempts.pop(entry_id, None)
        await self.state.redis.xack(self.stream, GROUP, entry_id)
        return 1

    # ---------------------------------------------------------------- handlers
    async def handle(self, event: dict[str, str]) -> None:
        etype = event.get("type", "")
        if etype not in ("subscription.activated", "subscription.plan_changed", *LIFECYCLE):
            return
        try:
            payload = json.loads(event.get("payload") or "{}")
            subscription_id = uuid.UUID(payload["subscription_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise PermanentError(f"bad payload: {exc}") from exc
        if etype == "subscription.activated":
            if payload.get("service_type") == "hosting":
                await self._activate(event, payload, subscription_id)
            return
        if etype == "subscription.plan_changed":
            if payload.get("service_type") == "hosting":
                await self._change_plan(subscription_id, payload.get("plan_code") or "")
            return
        await self._lifecycle(LIFECYCLE[etype], subscription_id)

    async def _activate(self, event: dict, payload: dict, subscription_id: uuid.UUID) -> None:
        settings = self.state.settings
        try:
            data = AccountCreate(
                user_id=event.get("user_id") or "",
                plan_code=payload.get("plan_code") or "",
                domain=payload.get("resource_ref") or "",
                subscription_id=subscription_id,
            )
        except ValidationError as exc:
            await self._failed_order(event, payload, f"invalid order: {exc.errors()[0]['msg']}")
            raise PermanentError(str(exc)) from exc
        if data.plan_code not in settings.hosting_plan_presets:
            await self._failed_order(event, payload, f"plan {data.plan_code} has no preset")
            raise PermanentError(f"no preset for plan {data.plan_code}")

        async with self.state.sessionmaker() as session:
            account = await session.scalar(
                select(HostingAccount).where(HostingAccount.subscription_id == subscription_id)
            )
            if account is None:
                zone = settings.free_subdomain_zone
                holder = await session.scalar(
                    select(HostingAccount).where(HostingAccount.domain == data.domain)
                )
                live = holder is not None and holder.status != AccountStatus.TERMINATED
                if live and not is_free_address(data.domain, zone):
                    await self._failed_order(event, payload, "domain already hosted")
                    raise PermanentError(f"{data.domain} already has hosting account {holder.id}")
                try:  # a taken free address is replaced by the nearest available one
                    domain, free = await addresses_for(
                        session, data.domain, zone, replace_taken=True
                    )
                except AddressError as exc:
                    await self._failed_order(event, payload, f"address not allowed: {exc.reason}")
                    raise PermanentError(f"{data.domain}: {exc.reason}") from exc
                stale = await session.scalar(
                    select(HostingAccount).where(
                        HostingAccount.domain == domain,
                        HostingAccount.status == AccountStatus.TERMINATED,
                    )
                )
                if stale is not None:  # free the name; the terminated record stays
                    stale.domain = f"{stale.id}.terminated"
                    await session.flush()
                if domain != data.domain:
                    logger.warning(
                        "free address was taken, ordered the nearest one",
                        extra={"ordered": data.domain, "given": domain},
                    )
                account = HostingAccount(
                    user_id=data.user_id,
                    subscription_id=subscription_id,
                    plan_code=data.plan_code,
                    domain=domain,
                    free_subdomain=free,
                    panel_username=generate_username(domain),
                    server=settings.hosting_server_name,
                )
                session.add(account)
                await session.commit()
                logger.info(
                    "hosting account ordered",
                    extra={"account_id": str(account.id), "plan": data.plan_code},
                )
            account_id, status = account.id, account.status

        if status in (AccountStatus.PENDING, AccountStatus.FAILED, AccountStatus.PROVISIONING):
            # The panel password is never shown here: the customer sets one with
            # POST /accounts/{id}/password (the "ready" e-mail says so).
            if status == AccountStatus.PROVISIONING:  # interrupted run: let it retry
                async with self.state.sessionmaker() as session:
                    stuck = await session.get(HostingAccount, account_id)
                    stuck.status = AccountStatus.FAILED
                    await session.commit()
            await provision_account(self.state, account_id, generate_password())
            async with self.state.sessionmaker() as session:
                done = await session.get(HostingAccount, account_id)
                if done.status == AccountStatus.FAILED:  # panel error: retry the event
                    raise ISPManagerError(done.last_error or "provisioning failed")

    async def _change_plan(self, subscription_id: uuid.UUID, plan_code: str) -> None:
        if plan_code not in self.state.settings.hosting_plan_presets:
            raise PermanentError(f"no preset for plan {plan_code}")
        async with self.state.sessionmaker() as session:
            account = await session.scalar(
                select(HostingAccount).where(HostingAccount.subscription_id == subscription_id)
            )
            if account is None or account.status == AccountStatus.TERMINATED:
                return
            if account.status not in (AccountStatus.ACTIVE, AccountStatus.SUSPENDED):
                raise ISPManagerError(f"account is {account.status}; retry later")
            await plans.apply_plan(self.state, session, account, plan_code)

    async def _lifecycle(self, target: AccountStatus, subscription_id: uuid.UUID) -> None:
        async with self.state.sessionmaker() as session:
            account = await session.scalar(
                select(HostingAccount).where(HostingAccount.subscription_id == subscription_id)
            )
            if account is None or account.status == target:
                return  # not a hosting subscription, or already done
            if account.status not in lifecycle.ALLOWED_FROM[target]:
                logger.info(
                    "billing event needs no account change",
                    extra={
                        "account_id": str(account.id),
                        "status": account.status,
                        "target": target.value,
                    },
                )
                return
            await lifecycle.transition(self.state, session, account, target)

    async def _failed_order(self, event: dict, payload: dict, reason: str) -> None:
        await emit(
            self.state,
            "hosting.account.failed",
            user_id=event.get("user_id") or None,
            payload={
                "account_id": "",
                "domain": payload.get("resource_ref", ""),
                "subscription_id": payload.get("subscription_id", ""),
                "error": reason,
            },
        )
