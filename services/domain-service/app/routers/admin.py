"""Staff API (admin.xosting.net > Domenlar): prices, zones, registrar jobs."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from xosting_shared.security import Principal
from xosting_shared.security.fastapi import require_staff

from .. import pricing, registrar
from ..db import get_session
from ..models import Domain, DomainStatus, JobOp, JobState, Provider, TldPrice
from ..registrar_api import RegistrarError
from ..validation import InvalidDomain, normalise_domain

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/domains/admin", tags=["domains-admin"])

Session = Annotated[AsyncSession, Depends(get_session)]
Staff = Annotated[Principal, Depends(require_staff)]

CONTACT_KEYS = (
    "firstName",
    "lastName",
    "organization",
    "email",
    "phone",
    "country",
    "city",
    "address1",
    "postalCode",
)


# ------------------------------------------------------------------- settings
class SettingsIn(BaseModel):
    markup_percent: Decimal = Field(ge=0, le=500)
    round_to: int = Field(ge=1, le=100000)
    rate_mode: Literal["cbu", "manual"]
    manual_rate: Decimal | None = Field(None, gt=1000, lt=100000)
    auto_register: bool
    registrant_mode: Literal["company", "customer"]
    company_contact: dict[str, str] = {}


class SettingsOut(SettingsIn):
    cbu_rate: Decimal | None
    cbu_rate_date: str | None
    rate: Decimal | None
    connected: bool
    last_sync_at: datetime | None
    last_sync_error: str | None
    zones_total: int
    zones_enabled: int
    zones_sellable: int
    company_contact_complete: bool


async def _settings_out(request: Request, session: AsyncSession) -> SettingsOut:
    row = await pricing.get_settings_row(session)
    await session.commit()
    total = await session.scalar(select(func.count()).select_from(TldPrice)) or 0
    enabled = await session.scalar(select(func.count()).where(TldPrice.enabled.is_(True))) or 0
    rows = (await session.scalars(select(TldPrice).where(TldPrice.enabled.is_(True)))).all()
    every = (await session.scalars(select(TldPrice))).all()
    starting = pricing.fallback_zones(every, request.app.state.settings.tld_prices)
    known = {r.tld for r in every}
    total += sum(1 for tld in starting if tld not in known)
    enabled += sum(1 for tld in starting if tld not in known)
    api = getattr(request.app.state, "registrar", None)
    contact = row.company_contact or {}
    return SettingsOut(
        markup_percent=row.markup_percent,
        round_to=row.round_to,
        rate_mode=row.rate_mode,
        manual_rate=row.manual_rate,
        auto_register=row.auto_register,
        registrant_mode=row.registrant_mode,
        company_contact={k: str(v) for k, v in contact.items()},
        cbu_rate=row.cbu_rate,
        cbu_rate_date=row.cbu_rate_date,
        rate=pricing.effective_rate(row),
        connected=bool(api and api.configured),
        last_sync_at=row.last_sync_at,
        last_sync_error=row.last_sync_error,
        zones_total=total,
        zones_enabled=enabled,
        zones_sellable=sum(1 for r in rows if pricing.sellable(r)) + len(starting),
        company_contact_complete=all(contact.get(f) for f in registrar.CONTACT_FIELDS),
    )


@router.get("/settings", response_model=SettingsOut)
async def get_settings(request: Request, session: Session, _: Staff) -> SettingsOut:
    return await _settings_out(request, session)


@router.put("/settings", response_model=SettingsOut)
async def put_settings(
    payload: SettingsIn, request: Request, session: Session, _: Staff
) -> SettingsOut:
    if payload.rate_mode == "manual" and payload.manual_rate is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter the exchange rate.")
    row = await pricing.get_settings_row(session)
    contact = {k: v.strip() for k, v in payload.company_contact.items() if k in CONTACT_KEYS and v}
    if "country" in contact:
        contact["country"] = contact["country"].upper()
    if contact != (row.company_contact or {}):
        row.company_contact = contact
        row.company_contact_id = None  # saved again at the registrar with the next order
    row.markup_percent = payload.markup_percent
    row.round_to = payload.round_to
    row.rate_mode = payload.rate_mode
    row.manual_rate = payload.manual_rate
    row.auto_register = payload.auto_register
    row.registrant_mode = payload.registrant_mode
    await session.flush()
    await pricing.recompute(session)
    await pricing.publish(session, request.app.state.redis, request.app.state.settings.tld_prices)
    await session.commit()
    return await _settings_out(request, session)


@router.post("/sync", response_model=SettingsOut)
async def sync_now(request: Request, session: Session, _: Staff) -> SettingsOut:
    """Fetch the exchange rate and registrar prices now."""
    await pricing.sync(
        session,
        request.app.state.redis,
        request.app.state.registrar,
        fallback=request.app.state.settings.tld_prices,
    )
    return await _settings_out(request, session)


class TestOut(BaseModel):
    ok: bool
    message: str


@router.post("/test", response_model=TestOut)
async def test_connection(request: Request, _: Staff) -> TestOut:
    api = request.app.state.registrar
    if not api.configured:
        return TestOut(ok=False, message="Registrator API kaliti .env faylida yo'q.")
    try:
        await api.available([f"xosting-check-{uuid.uuid4().hex[:10]}.com"])
    except RegistrarError as exc:
        return TestOut(ok=False, message=str(exc)[:300])
    return TestOut(ok=True, message="Ulanish ishlayapti.")


# ----------------------------------------------------------------------- zones
class ZoneOut(BaseModel):
    tld: str
    provider: str
    enabled: bool
    sort_order: int
    cost_register: Decimal | None
    cost_renew: Decimal | None
    cost_transfer: Decimal | None
    markup_percent: Decimal | None
    manual_register: Decimal | None
    manual_renew: Decimal | None
    manual_transfer: Decimal | None
    price_register: Decimal | None
    price_renew: Decimal | None
    price_transfer: Decimal | None
    cost_synced_at: datetime | None
    domains: int = 0
    # sold at the static starting price until the registrar's prices arrive
    temporary: bool = False

    model_config = {"from_attributes": True}

    @field_validator(
        "manual_register",
        "manual_renew",
        "manual_transfer",
        "price_register",
        "price_renew",
        "price_transfer",
    )
    @classmethod
    def _whole(cls, value):
        return pricing.whole(value)


class ZonePage(BaseModel):
    items: list[ZoneOut]
    total: int


def _temporary(item: ZoneOut, price: Decimal) -> ZoneOut:
    item.temporary = True
    item.price_register = item.price_renew = item.price_transfer = pricing.whole(price)
    return item


@router.get("/tlds", response_model=ZonePage)
async def list_zones(
    request: Request,
    session: Session,
    _: Staff,
    q: str = "",
    enabled: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ZonePage:
    query = select(TldPrice)
    if q.strip():
        query = query.where(TldPrice.tld.ilike(f"%{q.strip().lower().lstrip('.')}%"))
    if enabled is not None:
        query = query.where(TldPrice.enabled.is_(enabled))
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (
        await session.scalars(
            query.order_by(TldPrice.enabled.desc(), TldPrice.sort_order, TldPrice.tld)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    counts = dict(
        (
            await session.execute(
                select(Domain.tld, func.count())
                .where(Domain.tld.in_([r.tld for r in rows]))
                .group_by(Domain.tld)
            )
        ).all()
    )
    every = (await session.scalars(select(TldPrice))).all()
    starting = pricing.fallback_zones(every, request.app.state.settings.tld_prices)
    items = []
    for row in rows:
        item = ZoneOut.model_validate(row)
        item.domains = counts.get(row.tld, 0)
        items.append(_temporary(item, starting[row.tld]) if row.tld in starting else item)
    # zones of the starting list that have no row yet (before the first price sync)
    known = {row.tld for row in every}
    needle = q.strip().lower().lstrip(".")
    for tld, price in starting.items():
        if tld in known or (needle and needle not in tld) or enabled is False or offset:
            continue
        blank = ZoneOut(
            tld=tld, provider=Provider.AUTO, enabled=True, sort_order=900,
            cost_register=None, cost_renew=None, cost_transfer=None, markup_percent=None,
            manual_register=None, manual_renew=None, manual_transfer=None,
            price_register=None, price_renew=None, price_transfer=None, cost_synced_at=None,
        )  # fmt: skip
        items.append(_temporary(blank, price))
        total += 1
    return ZonePage(items=items, total=total)


class ZoneIn(BaseModel):
    enabled: bool | None = None
    sort_order: int | None = Field(None, ge=0, le=100000)
    markup_percent: Decimal | None = Field(None, ge=0, le=500)
    manual_register: Decimal | None = Field(None, ge=0)
    manual_renew: Decimal | None = Field(None, ge=0)
    manual_transfer: Decimal | None = Field(None, ge=0)
    # fields sent as null clear the override
    clear: list[
        Literal["markup_percent", "manual_register", "manual_renew", "manual_transfer"]
    ] = []


async def _republish(request: Request, session: AsyncSession) -> None:
    await pricing.recompute(session)
    await pricing.publish(session, request.app.state.redis, request.app.state.settings.tld_prices)
    await session.commit()


@router.put("/tlds/{tld}", response_model=ZoneOut)
async def update_zone(
    tld: str, payload: ZoneIn, request: Request, session: Session, _: Staff
) -> ZoneOut:
    tld = tld.lower().lstrip(".")
    starting = request.app.state.settings.tld_prices or {}
    row = await session.get(TldPrice, tld)
    if row is None and tld in starting:  # first edit of a zone from the starting list
        row = TldPrice(tld=tld, provider=Provider.AUTO, enabled=True, sort_order=900)
        session.add(row)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Zone not found.")
    for field, value in payload.model_dump(exclude_unset=True, exclude={"clear"}).items():
        if value is not None:
            setattr(row, field, value)
    for field in payload.clear:
        setattr(row, field, None)
    await _republish(request, session)
    if row.enabled and not row.price_register and tld not in starting:
        row.enabled = False
        await _republish(request, session)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This zone has no price yet: type a registration price or sync prices first.",
        )
    out = ZoneOut.model_validate(row)
    if row.enabled and not row.price_register:
        out = _temporary(out, Decimal(starting[tld]))
    return out


class ZoneCreate(BaseModel):
    tld: str = Field(min_length=2, max_length=63)
    manual_register: Decimal = Field(gt=0)
    manual_renew: Decimal | None = Field(None, gt=0)
    manual_transfer: Decimal | None = Field(None, gt=0)


@router.post("/tlds", response_model=ZoneOut, status_code=status.HTTP_201_CREATED)
async def add_manual_zone(
    payload: ZoneCreate, request: Request, session: Session, _: Staff
) -> ZoneOut:
    """A zone the registrar does not sell; staff registers its domains by hand."""
    tld = payload.tld.lower().strip().lstrip(".")
    try:
        normalise_domain(f"x.{tld}")
    except InvalidDomain as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid zone.") from exc
    if await session.get(TldPrice, tld) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This zone already exists.")
    row = TldPrice(
        tld=tld,
        provider=Provider.MANUAL,
        enabled=True,
        sort_order=500,
        manual_register=payload.manual_register,
        manual_renew=payload.manual_renew,
        manual_transfer=payload.manual_transfer,
    )
    session.add(row)
    await _republish(request, session)
    return ZoneOut.model_validate(row)


class BulkIn(BaseModel):
    tlds: list[str] = Field(min_length=1, max_length=1000)
    enabled: bool


@router.post("/tlds/bulk", response_model=dict)
async def bulk_enable(payload: BulkIn, request: Request, session: Session, _: Staff) -> dict:
    rows = (
        await session.scalars(
            select(TldPrice).where(TldPrice.tld.in_([t.lower().lstrip(".") for t in payload.tlds]))
        )
    ).all()
    changed = 0
    for row in rows:
        if payload.enabled and not row.price_register:
            continue  # nothing to sell it at
        row.enabled = payload.enabled
        changed += 1
    await _republish(request, session)
    return {"changed": changed, "skipped": len(rows) - changed}


# --------------------------------------------------------------------- domains
class AdminDomainOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    tld: str
    status: str
    provider: str
    years: int
    auto_renew: bool
    nameservers: list[str]
    registered_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    job_op: str | None
    job_state: str | None
    attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    queued_renew_years: int
    stage: str = ""

    model_config = {"from_attributes": True}


class DomainPage(BaseModel):
    items: list[AdminDomainOut]
    total: int
    needs_action: int


def _admin_out(domain: Domain) -> AdminDomainOut:
    out = AdminDomainOut.model_validate(domain)
    out.stage = registrar.customer_stage(domain)
    return out


ACTION_STATES = (JobState.FAILED, JobState.HELD, JobState.MANUAL)


@router.get("/domains", response_model=DomainPage)
async def list_all_domains(
    session: Session,
    _: Staff,
    q: str = "",
    state: Literal["all", "action", "in_progress", "awaiting_payment", "active", "expired"] = "all",
    user_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DomainPage:
    query = select(Domain)
    if q.strip():
        query = query.where(Domain.name.ilike(f"%{q.strip().lower()}%"))
    if user_id:
        query = query.where(Domain.user_id == user_id)
    match state:
        case "action":
            query = query.where(Domain.job_state.in_(ACTION_STATES))
        case "in_progress":
            query = query.where(Domain.job_state.in_([JobState.QUEUED, JobState.SUBMITTED]))
        case "awaiting_payment":
            query = query.where(Domain.job_state == JobState.AWAITING_PAYMENT)
        case "active":
            query = query.where(Domain.status == DomainStatus.ACTIVE)
        case "expired":
            query = query.where(Domain.status == DomainStatus.EXPIRED)
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    needs = (
        await session.scalar(select(func.count()).where(Domain.job_state.in_(ACTION_STATES))) or 0
    )
    rows = (
        await session.scalars(query.order_by(Domain.updated_at.desc()).limit(limit).offset(offset))
    ).all()
    return DomainPage(items=[_admin_out(d) for d in rows], total=total, needs_action=needs)


async def _domain(session: AsyncSession, domain_id: uuid.UUID) -> Domain:
    domain = await session.get(Domain, domain_id)
    if domain is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Domain not found.")
    return domain


@router.post("/domains/{domain_id}/retry", response_model=AdminDomainOut)
async def retry_job(domain_id: uuid.UUID, session: Session, _: Staff) -> AdminDomainOut:
    """Send a failed or held job to the registrar again."""
    domain = await _domain(session, domain_id)
    if domain.job_state not in (*ACTION_STATES, JobState.QUEUED):
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing to retry.")
    if domain.job_state == JobState.FAILED and domain.operation_id:
        domain.job_state = JobState.SUBMITTED  # poll the registrar's answer again
    else:
        domain.job_state = JobState.QUEUED
        domain.operation_id = None
    domain.attempts = 0
    domain.next_attempt_at = None
    await session.commit()
    return _admin_out(domain)


class CompleteIn(BaseModel):
    expires_at: datetime | None = None


@router.post("/domains/{domain_id}/complete", response_model=AdminDomainOut)
async def complete_job(
    domain_id: uuid.UUID, payload: CompleteIn, request: Request, session: Session, _: Staff
) -> AdminDomainOut:
    """The job was done by hand (local registry, registrar website...)."""
    domain = await _domain(session, domain_id)
    if domain.job_state in (None, JobState.DONE, JobState.AWAITING_PAYMENT):
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no paid job to complete.")
    await registrar.finish(session, request.app.state, None, domain)
    if payload.expires_at:
        domain.expires_at = payload.expires_at
    await session.commit()
    return _admin_out(domain)


@router.post("/domains/{domain_id}/cancel", response_model=AdminDomainOut)
async def cancel_job(domain_id: uuid.UUID, session: Session, _: Staff) -> AdminDomainOut:
    """Drop an unpaid order or a job that will not be done (refund it in billing)."""
    domain = await _domain(session, domain_id)
    if domain.job_state == JobState.SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, "The registrar is working on it already.")
    if domain.status in (DomainStatus.PENDING_REGISTRATION, DomainStatus.PENDING_TRANSFER):
        domain.status = DomainStatus.CANCELLED
    domain.job_state = None
    domain.job_op = None
    domain.last_error = None
    await session.commit()
    return _admin_out(domain)


@router.post("/domains/{domain_id}/refresh", response_model=AdminDomainOut)
async def refresh_domain(
    domain_id: uuid.UUID, request: Request, session: Session, _: Staff
) -> AdminDomainOut:
    """Copy the expiry date and nameservers from the registrar."""
    domain = await _domain(session, domain_id)
    api = request.app.state.registrar
    if domain.provider != Provider.AUTO or not api.configured:
        raise HTTPException(status.HTTP_409_CONFLICT, "This domain is not at the registrar.")
    try:
        info = await api.info(domain.name)
    except RegistrarError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)[:300]) from exc
    domain.expires_at = registrar.parse_time(info.get("expirationDate")) or domain.expires_at
    domain.registered_at = (
        registrar.parse_time(info.get("registrationDate")) or domain.registered_at
    )
    hosts = (info.get("nameservers") or {}).get("hosts")
    if hosts:
        domain.nameservers = [h.lower() for h in hosts]
    domain.registrar_synced_at = registrar.utcnow()
    await session.commit()
    return _admin_out(domain)


class RenewIn(BaseModel):
    years: int = Field(1, ge=1, le=10)


@router.post("/domains/{domain_id}/renew", response_model=AdminDomainOut)
async def renew_now(
    domain_id: uuid.UUID, payload: RenewIn, session: Session, _: Staff
) -> AdminDomainOut:
    """Renew without an invoice (goodwill, or a renewal paid outside the system)."""
    domain = await _domain(session, domain_id)
    if domain.status not in (DomainStatus.ACTIVE, DomainStatus.EXPIRED):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a registered domain can be renewed.")
    if domain.job_state in (JobState.QUEUED, JobState.SUBMITTED):
        domain.queued_renew_years = (domain.queued_renew_years or 0) + payload.years
    else:
        registrar._start(domain, JobOp.RENEW, years=payload.years)
    await session.commit()
    return _admin_out(domain)
