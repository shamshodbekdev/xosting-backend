"""Registrar jobs: paid orders -> registered, transferred and renewed domains.

billing-service publishes the subscription lifecycle; :func:`handle_event` turns a paid
domain order into a job on the ``Domain`` row, and :func:`run_jobs` (called by
``app.worker`` every few seconds) moves each job along::

    awaiting_payment --paid--> queued --submit--> submitted --poll--> done
                                  |                    |
                                  +--> held (auto registration off / not connected)
                                  +--> manual (zone sold by hand, e.g. .uz)
                                  +--> failed (needs staff; see last_error)

Everything a customer sees comes from :func:`customer_stage`; registrar errors stay in
``last_error`` for staff.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import pricing
from .db import aware, utcnow
from .models import (
    Domain,
    DomainStatus,
    JobOp,
    JobState,
    PricingSettings,
    Provider,
    RegistrantContact,
    TldPrice,
)
from .registrar_api import RegistrarAPI, RegistrarError

logger = logging.getLogger(__name__)

PLAN_OPS = {
    "domain-registration": JobOp.REGISTER,
    "domain-transfer": JobOp.TRANSFER,
    "domain-renewal": JobOp.RENEW,
}
MAX_ATTEMPTS = 8
POLL_SECONDS = 20
TRANSFER_POLL_SECONDS = 600  # a transfer takes days: poll gently
CONTACT_FIELDS = ("firstName", "lastName", "email", "address1", "city", "country", "phone")
ACTIVE_JOBS = (JobState.QUEUED, JobState.SUBMITTED)


class ContactMissing(Exception):
    pass


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def customer_stage(domain: Domain) -> str:
    """One word the dashboard explains in plain language."""
    if domain.status == DomainStatus.ACTIVE and domain.job_state not in ACTIVE_JOBS:
        return "active"
    if domain.status in (DomainStatus.EXPIRED, DomainStatus.SUSPENDED, DomainStatus.CANCELLED):
        return str(domain.status)
    if domain.job_state == JobState.AWAITING_PAYMENT:
        return "awaiting_payment"
    if domain.job_state == JobState.FAILED:
        return "delayed"  # staff is on it; held/manual jobs simply look "in progress"
    if domain.job_op == JobOp.RENEW:
        return "renewing"
    if domain.job_op == JobOp.TRANSFER:
        return "transferring"
    return "registering"


# ----------------------------------------------------------------------- events
async def _emit(state, event_type: str, domain: Domain, **extra) -> None:
    from .events import emit

    await emit(
        state,
        event_type,
        user_id=str(domain.user_id),
        payload={"domain_id": str(domain.id), "domain": domain.name, **extra},
    )


async def handle_event(session: AsyncSession, state, event: dict, payload: dict) -> str | None:
    """Turn a billing event into a registrar job. Returns what was done (for logs/tests)."""
    if payload.get("service_type") != "domain":
        return None
    etype = event.get("type")
    plan_op = PLAN_OPS.get(payload.get("plan_code") or "")
    if plan_op is None or etype not in ("subscription.activated", "subscription.renewed"):
        return None
    op = JobOp.RENEW if etype == "subscription.renewed" else plan_op
    name = (payload.get("resource_ref") or "").strip().lower()
    if not name:
        return None
    domain = await session.scalar(select(Domain).where(Domain.name == name))
    user_id = event.get("user_id")

    if domain is None:
        if op == JobOp.RENEW or not user_id:
            logger.error("paid domain order without a domain", extra={"domain": name})
            return "unknown-domain"
        zones = {row.tld: row for row in (await session.scalars(select(TldPrice))).all()}
        zone = pricing.zone_of(name, set(zones)) or name.rsplit(".", 1)[-1]
        provider = zones[zone].provider if zone in zones else Provider.AUTO
        domain = Domain(
            user_id=uuid.UUID(user_id),
            name=name,
            tld=zone,
            status=DomainStatus.PENDING_TRANSFER
            if op == JobOp.TRANSFER
            else DomainStatus.PENDING_REGISTRATION,
            nameservers=list(state.settings.default_nameservers),
            provider=provider,
        )
        session.add(domain)

    if payload.get("subscription_id"):
        domain.subscription_id = uuid.UUID(payload["subscription_id"])
    if op == JobOp.RENEW:
        if domain.job_state in ACTIVE_JOBS or domain.status not in (
            DomainStatus.ACTIVE,
            DomainStatus.EXPIRED,
        ):
            domain.queued_renew_years = (domain.queued_renew_years or 0) + 1
            await session.commit()
            return "renew-queued"
        _start(domain, JobOp.RENEW, years=1)
    else:
        if domain.status == DomainStatus.ACTIVE or domain.job_state in ACTIVE_JOBS:
            return "already-handled"
        _start(domain, op, years=domain.years or 1)
    await session.commit()
    return f"{op}-queued"


def _start(domain: Domain, op: str, *, years: int) -> None:
    domain.job_op = op
    domain.job_state = JobState.QUEUED
    domain.job_years = years
    domain.attempts = 0
    domain.operation_id = None
    domain.last_error = None
    domain.next_attempt_at = None


# ------------------------------------------------------------------------- jobs
async def _contact_id(session: AsyncSession, api: RegistrarAPI, domain: Domain) -> str:
    settings = await pricing.get_settings_row(session)
    if settings.registrant_mode == "customer":
        contact = await session.get(RegistrantContact, domain.user_id)
        if contact is None or any(not contact.data.get(f) for f in CONTACT_FIELDS):
            raise ContactMissing("the customer has not filled in the domain owner details")
        if not contact.registrar_id:
            contact.registrar_id = await api.save_contact(contact.data)
        return contact.registrar_id
    data = settings.company_contact or {}
    if any(not data.get(f) for f in CONTACT_FIELDS):
        raise ContactMissing("company contact details are not filled in (admin > Domenlar)")
    if not settings.company_contact_id:
        settings.company_contact_id = await api.save_contact(data)
    return settings.company_contact_id


async def _fail(state, domain: Domain, message: str, *, held: bool = False) -> None:
    first = domain.job_state not in (JobState.FAILED, JobState.HELD)
    domain.job_state = JobState.HELD if held else JobState.FAILED
    domain.last_error = message[:2000]
    domain.next_attempt_at = None
    if first:
        await _emit(
            state,
            "domain.action_required",
            domain,
            op=domain.job_op,
            reason="held" if held else "failed",
            error=message[:300],
        )


async def submit(session: AsyncSession, state, api: RegistrarAPI, domain: Domain) -> None:
    settings: PricingSettings = await pricing.get_settings_row(session)
    if domain.provider == Provider.MANUAL:
        domain.job_state = JobState.MANUAL
        await _emit(state, "domain.action_required", domain, op=domain.job_op, reason="manual")
        return
    if not api.configured:
        await _fail(state, domain, "registrar API is not connected", held=True)
        return
    if not settings.auto_register:
        await _fail(state, domain, "automatic registration is switched off", held=True)
        return
    try:
        if domain.job_op == JobOp.RENEW:
            info = await api.info(domain.name)
            operation = await api.renew(domain.name, domain.job_years, info["expirationDate"])
        else:
            contact_id = await _contact_id(session, api, domain)
            if domain.job_op == JobOp.TRANSFER:
                if not domain.auth_code:
                    raise ContactMissing("the transfer code (EPP) is missing")
                operation = await api.transfer(domain.name, domain.auth_code, contact_id)
            else:
                operation = await api.register(domain.name, domain.job_years, contact_id)
    except ContactMissing as exc:
        domain.attempts = (domain.attempts or 0) + 1
        await _fail(state, domain, str(exc), held=True)
        return
    except RegistrarError as exc:
        domain.attempts = (domain.attempts or 0) + 1
        if exc.retryable and domain.attempts < MAX_ATTEMPTS:
            domain.last_error = str(exc)[:2000]
            domain.next_attempt_at = utcnow() + timedelta(minutes=min(2**domain.attempts, 60))
            return
        await _fail(state, domain, str(exc))
        return
    domain.operation_id = operation
    domain.job_state = JobState.SUBMITTED
    domain.last_error = None
    domain.next_attempt_at = utcnow() + timedelta(seconds=POLL_SECONDS)


async def poll(session: AsyncSession, state, api: RegistrarAPI, domain: Domain) -> None:
    try:
        operation = await api.operation(domain.operation_id or "")
    except RegistrarError as exc:
        domain.last_error = str(exc)[:2000]
        domain.next_attempt_at = utcnow() + timedelta(minutes=2)
        return
    if operation.status == "pending":
        wait = TRANSFER_POLL_SECONDS if domain.job_op == JobOp.TRANSFER else POLL_SECONDS
        domain.next_attempt_at = utcnow() + timedelta(seconds=wait)
        return
    if operation.status != "success":
        await _fail(state, domain, f"registrar operation failed: {operation.details}")
        return
    await finish(session, state, api, domain)


async def finish(session: AsyncSession, state, api: RegistrarAPI | None, domain: Domain) -> None:
    """The registrar finished the job: record the dates and tell the customer."""
    op = domain.job_op
    info: dict = {}
    if api is not None and api.configured:
        if op != JobOp.RENEW:
            try:
                await api.set_nameservers(domain.name, domain.nameservers)
            except RegistrarError as exc:  # the domain is ours anyway; staff can fix NS later
                logger.warning(
                    "nameservers not set", extra={"domain": domain.name, "error": str(exc)}
                )
        try:
            info = await api.info(domain.name)
        except RegistrarError as exc:
            logger.warning("domain info failed", extra={"domain": domain.name, "error": str(exc)})
    now = utcnow()
    expires = parse_time(info.get("expirationDate"))
    if op == JobOp.RENEW:
        current = aware(domain.expires_at)
        base = current if current and current > now else now
        domain.expires_at = expires or base + timedelta(days=365 * domain.job_years)
    else:
        domain.registered_at = parse_time(info.get("registrationDate")) or now
        domain.expires_at = expires or now + timedelta(days=365 * domain.job_years)
    domain.status = DomainStatus.ACTIVE
    domain.job_state = JobState.DONE
    domain.operation_id = None
    domain.last_error = None
    domain.next_attempt_at = None
    domain.registrar_synced_at = now if info else domain.registrar_synced_at
    event = {
        JobOp.REGISTER: "domain.registered",
        JobOp.TRANSFER: "domain.transferred",
        JobOp.RENEW: "domain.renewed",
    }[JobOp(op)]
    await _emit(state, event, domain, expires_at=domain.expires_at.isoformat())


async def run_jobs(session: AsyncSession, state, api: RegistrarAPI, limit: int = 20) -> int:
    """Advance every job that is due. Returns how many domains were touched."""
    now = utcnow()
    due = (
        await session.scalars(
            select(Domain)
            .where(
                Domain.job_state.in_([JobState.QUEUED, JobState.SUBMITTED]),
                or_(Domain.next_attempt_at.is_(None), Domain.next_attempt_at <= now),
            )
            .order_by(Domain.updated_at)
            .limit(limit)
        )
    ).all()
    for domain in due:
        if domain.job_state == JobState.QUEUED:
            await submit(session, state, api, domain)
        else:
            await poll(session, state, api, domain)
        await session.commit()

    # renewals paid while another job ran
    waiting = (
        await session.scalars(
            select(Domain)
            .where(
                Domain.queued_renew_years > 0,
                Domain.status.in_([DomainStatus.ACTIVE, DomainStatus.EXPIRED]),
                or_(Domain.job_state.is_(None), Domain.job_state.not_in(ACTIVE_JOBS)),
            )
            .limit(limit)
        )
    ).all()
    for domain in waiting:
        years = domain.queued_renew_years
        domain.queued_renew_years = 0
        _start(domain, JobOp.RENEW, years=years)
        await session.commit()
    return len(due) + len(waiting)


async def sync_registrar(session: AsyncSession, api: RegistrarAPI) -> int:
    """Copy expiry dates from the registrar; mark lapsed domains expired."""
    now = utcnow()
    updated = 0
    if api.configured:
        remote = {str(item.get("name", "")).lower(): item for item in await api.list_domains()}
        rows = (await session.scalars(select(Domain).where(Domain.provider == Provider.AUTO))).all()
        for domain in rows:
            item = remote.get(domain.name)
            if item is None:
                continue
            expires = parse_time(item.get("expirationDate"))
            if expires and expires != aware(domain.expires_at):
                domain.expires_at = expires
                updated += 1
            domain.registrar_synced_at = now
    lapsed = (
        await session.scalars(
            select(Domain).where(Domain.status == DomainStatus.ACTIVE, Domain.expires_at < now)
        )
    ).all()
    for domain in lapsed:
        domain.status = DomainStatus.EXPIRED
    await session.commit()
    return updated + len(lapsed)
