import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from xosting_shared.security import Principal
from xosting_shared.security.fastapi import get_current_principal, require_staff

from .. import catalog, pricing, registrar
from ..db import get_session
from ..events import emit
from ..models import (
    DnsRecord,
    Domain,
    DomainStatus,
    JobOp,
    JobState,
    Provider,
    RecordType,
    RegistrantContact,
)
from ..rdap import Availability
from ..registrar_api import RegistrarError
from ..schemas import (
    AuthCodeOut,
    AvailabilityOut,
    ContactIn,
    ContactOut,
    DomainCreate,
    DomainOut,
    DomainUpdate,
    RecordIn,
    RecordOut,
    SearchOut,
    SearchResult,
    TldPrice,
)
from ..validation import normalise_domain

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/domains", tags=["domains"])

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
Staff = Annotated[Principal, Depends(require_staff)]

SEARCH_ZONES = 11  # popular zones shown next to the exact match


async def _zones(request: Request, session: AsyncSession) -> dict[str, catalog.Zone]:
    return await catalog.zones(session, request.app.state.settings.tld_prices)


def _split(raw: str, zones: dict[str, catalog.Zone]) -> tuple[str, catalog.Zone]:
    try:
        return catalog.split(raw, zones)
    except catalog.OrderError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


def to_out(domain: Domain, zones: dict[str, catalog.Zone] | None = None) -> DomainOut:
    out = DomainOut.model_validate(domain)
    out.stage = registrar.customer_stage(domain)
    out.action = domain.job_op if domain.job_state not in (None, JobState.DONE) else None
    zone = (zones or {}).get(domain.tld)
    out.renew_price = zone.renew if zone else None
    return out


async def _get_domain(session: AsyncSession, domain_id: uuid.UUID, principal: Principal) -> Domain:
    domain = await session.get(Domain, domain_id)
    if domain is None or (not principal.is_staff and str(domain.user_id) != principal.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Domain not found.")
    return domain


async def _ensure_no_cname_conflict(
    session: AsyncSession,
    domain_id: uuid.UUID,
    payload: RecordIn,
    exclude_id: uuid.UUID | None = None,
) -> None:
    """RFC 1034 §3.6.2: a CNAME cannot coexist with any other record at the same name."""
    query = select(DnsRecord.type).where(
        DnsRecord.domain_id == domain_id, DnsRecord.name == payload.name
    )
    if exclude_id is not None:
        query = query.where(DnsRecord.id != exclude_id)
    existing = set(await session.scalars(query))
    if (payload.type == RecordType.CNAME and existing) or RecordType.CNAME in existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "A CNAME cannot coexist with other records of the same name."
        )


# ---- public -------------------------------------------------------------------
@router.get("/tlds", response_model=list[TldPrice])
async def list_tlds(request: Request, session: Session) -> list[TldPrice]:
    """Every zone on sale with its yearly prices (UZS)."""
    return [
        TldPrice(
            tld=z.tld,
            price_per_year=z.register,
            register=z.register,
            renew=z.renew,
            transfer=z.transfer,
        )
        for z in (await _zones(request, session)).values()
    ]


@router.get("/availability", response_model=AvailabilityOut)
async def check_availability(
    request: Request, session: Session, name: Annotated[str, Query(min_length=3, max_length=253)]
) -> AvailabilityOut:
    zones = await _zones(request, session)
    domain, zone = _split(name, zones)
    answer = (await catalog.check(request.app.state, session, [(domain, zone)]))[domain]
    status_ = {"available": Availability.AVAILABLE, "unknown": Availability.UNKNOWN}.get(
        answer, Availability.TAKEN
    )
    return AvailabilityOut(
        domain=domain,
        status=status_,
        price_per_year=zone.register if status_ != Availability.TAKEN else None,
    )


@router.get("/search", response_model=SearchOut)
async def search(
    request: Request, session: Session, q: Annotated[str, Query(min_length=1, max_length=253)]
) -> SearchOut:
    """``mybrand`` or ``mybrand.com`` -> that name in the popular zones, with prices."""
    zones = await _zones(request, session)
    if not zones:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Domain sales are paused.")
    raw = q.strip().lower().removeprefix("http://").removeprefix("https://").split("/")[0]
    exact_zone = None
    if "." in raw.strip("."):
        name, exact_zone = _split(raw, zones)
        label = name[: -len(exact_zone.tld) - 1]
    else:
        try:
            label = normalise_domain(f"{raw}.com").removesuffix(".com")
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if "." in label:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid domain name.")
    picks = [z for z in zones.values() if exact_zone is None or z.tld != exact_zone.tld]
    picks = ([exact_zone] if exact_zone else []) + picks[: SEARCH_ZONES + (0 if exact_zone else 1)]
    names = [(f"{label}.{z.tld}", z) for z in picks]
    answers = await catalog.check(request.app.state, session, names)
    results = [
        SearchResult(
            domain=name,
            tld=z.tld,
            status=answers.get(name, "unknown"),
            register=z.register,
            renew=z.renew,
            transfer=z.transfer,
        )
        for name, z in names
    ]
    exact = results[0] if exact_zone else None
    return SearchOut(
        query=q, label=label, exact=exact, results=results[1:] if exact_zone else results
    )


# ---- customer ---------------------------------------------------------------------
@router.get("", response_model=list[DomainOut])
async def list_domains(
    request: Request,
    session: Session,
    principal: CurrentPrincipal,
    user_id: uuid.UUID | None = None,
    scope: Literal["all"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DomainOut]:
    query = select(Domain).order_by(Domain.created_at.desc()).limit(limit).offset(offset)
    # own domains by default, staff included (the dashboard); staff ask for others explicitly
    if principal.is_staff and user_id:
        query = query.where(Domain.user_id == user_id)
    elif not (principal.is_staff and scope == "all"):
        query = query.where(Domain.user_id == uuid.UUID(principal.user_id))
    zones = await _zones(request, session)
    return [to_out(d, zones) for d in await session.scalars(query)]


async def _contact_required(session: AsyncSession, user_id: uuid.UUID) -> bool:
    settings = await pricing.get_settings_row(session)
    if settings.registrant_mode != "customer":
        return False
    contact = await session.get(RegistrantContact, user_id)
    return contact is None or any(not contact.data.get(f) for f in registrar.CONTACT_FIELDS)


@router.get("/contact", response_model=ContactOut)
async def get_contact(session: Session, principal: CurrentPrincipal) -> ContactOut:
    user_id = uuid.UUID(principal.user_id)
    contact = await session.get(RegistrantContact, user_id)
    required = await _contact_required(session, user_id)
    await session.commit()
    form = (contact.data or {}).get("_form") if contact else None
    return ContactOut(required=required, contact=ContactIn(**form) if form else None)


@router.put("/contact", response_model=ContactOut)
async def put_contact(
    payload: ContactIn, session: Session, principal: CurrentPrincipal
) -> ContactOut:
    user_id = uuid.UUID(principal.user_id)
    contact = await session.get(RegistrantContact, user_id)
    data = {**payload.registry_format(), "_form": payload.model_dump()}
    if contact is None:
        session.add(RegistrantContact(user_id=user_id, data=data))
    elif contact.data != data:
        contact.data = data
        contact.registrar_id = None  # saved again with the next order
    await session.commit()
    return ContactOut(required=False, contact=payload)


@router.post("", response_model=DomainOut, status_code=status.HTTP_201_CREATED)
async def request_registration(
    payload: DomainCreate, request: Request, session: Session, principal: CurrentPrincipal
) -> DomainOut:
    """Record an order (register or transfer in). Paying its invoice starts the job."""
    zones = await _zones(request, session)
    name, zone = _split(payload.name, zones)
    transfer = payload.action == "transfer"
    if transfer and (zone.transfer is None or not (payload.auth_code or "").strip()):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Transfer needs the transfer code (EPP)."
            if zone.transfer
            else f".{zone.tld} domains cannot be transferred here.",
        )
    user_id = uuid.UUID(principal.user_id)
    existing = await session.scalar(select(Domain).where(Domain.name == name))
    if existing is not None:
        mine = existing.user_id == user_id and existing.job_state == JobState.AWAITING_PAYMENT
        if not mine and existing.status in catalog.HELD_STATUSES:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{name} is already registered.")
    answer = (await catalog.check(request.app.state, session, [(name, zone)]))[name]
    if existing is not None and existing.user_id == user_id:
        answer = "available" if not transfer else "taken"  # our own unpaid order
    if not transfer and answer in ("taken", "premium"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{name} is already registered.")
    if transfer and answer == "available":
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{name} is not registered yet: register it instead."
        )
    if await _contact_required(session, user_id):
        raise HTTPException(status.HTTP_428_PRECONDITION_REQUIRED, "Domain owner details needed.")

    settings = request.app.state.settings
    if existing is None:
        existing = Domain(user_id=user_id, name=name, tld=zone.tld)
        session.add(existing)
    elif existing.user_id != user_id:  # an old cancelled/expired row of someone else
        existing.user_id = user_id
    existing.tld = zone.tld
    existing.provider = zone.provider
    existing.years = payload.years
    existing.auto_renew = payload.auto_renew
    existing.nameservers = payload.nameservers or list(settings.default_nameservers)
    existing.status = (
        DomainStatus.PENDING_TRANSFER if transfer else DomainStatus.PENDING_REGISTRATION
    )
    existing.job_op = JobOp.TRANSFER if transfer else JobOp.REGISTER
    existing.job_state = JobState.AWAITING_PAYMENT
    existing.job_years = payload.years
    existing.auth_code = payload.auth_code.strip() if transfer and payload.auth_code else None
    existing.last_error = None
    await session.commit()

    price = (zone.transfer if transfer else zone.register) or zone.register
    await emit(
        request,
        "domain.registration_requested",
        user_id=principal.user_id,
        payload={
            "domain_id": str(existing.id),
            "domain": name,
            "years": existing.years,
            "action": payload.action,
            "amount": str(price * existing.years),
            "currency": "UZS",
        },
    )
    return to_out(existing, zones)


@router.get("/{domain_id}", response_model=DomainOut)
async def get_domain(
    domain_id: uuid.UUID, request: Request, session: Session, principal: CurrentPrincipal
) -> DomainOut:
    return to_out(await _get_domain(session, domain_id, principal), await _zones(request, session))


@router.patch("/{domain_id}", response_model=DomainOut)
async def update_domain(
    domain_id: uuid.UUID,
    payload: DomainUpdate,
    request: Request,
    session: Session,
    principal: CurrentPrincipal,
) -> DomainOut:
    domain = await _get_domain(session, domain_id, principal)
    changes = payload.model_dump(exclude_unset=True, exclude_none=True)
    hosts = changes.get("nameservers")
    if hosts and hosts != domain.nameservers and domain.status == DomainStatus.ACTIVE:
        api = getattr(request.app.state, "registrar", None)
        if domain.provider == Provider.AUTO and api is not None and api.configured:
            try:
                await api.set_nameservers(domain.name, hosts)
            except RegistrarError as exc:
                logger.warning("nameserver change failed", extra={"error": str(exc)})
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY,
                    "The registry did not accept these nameservers. Check them and try again.",
                ) from exc
    for field, value in changes.items():
        setattr(domain, field, value)
    await session.commit()
    return to_out(domain, await _zones(request, session))


@router.post("/{domain_id}/auth-code", response_model=AuthCodeOut)
async def transfer_out_code(
    domain_id: uuid.UUID, request: Request, session: Session, principal: CurrentPrincipal
) -> AuthCodeOut:
    """Unlock the domain and give its transfer (EPP) code, to move it elsewhere."""
    domain = await _get_domain(session, domain_id, principal)
    api = getattr(request.app.state, "registrar", None)
    if domain.status != DomainStatus.ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only an active domain can be transferred.")
    if domain.provider != Provider.AUTO or api is None or not api.configured:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Ask support for this domain's transfer code."
        )
    try:
        await api.set_transfer_lock(domain.name, False)
        code = await api.auth_code(domain.name)
    except RegistrarError as exc:
        logger.warning("auth code failed", extra={"error": str(exc)})
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Could not get the code right now. Try again later."
        ) from exc
    return AuthCodeOut(domain=domain.name, auth_code=code)


@router.post("/{domain_id}/activate", response_model=DomainOut)
async def activate_domain(
    domain_id: uuid.UUID, request: Request, session: Session, staff: Staff
) -> DomainOut:
    """Staff: the job was done by hand (e.g. a .uz domain at the local registry)."""
    domain = await _get_domain(session, domain_id, staff)
    if domain.status not in (DomainStatus.PENDING_REGISTRATION, DomainStatus.PENDING_TRANSFER):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Domain is {domain.status}.")
    domain.job_op = domain.job_op or JobOp.REGISTER
    await registrar.finish(session, request.app.state, None, domain)
    await session.commit()
    return to_out(domain, await _zones(request, session))


# ---- DNS records ----------------------------------------------------------------
@router.get("/{domain_id}/records", response_model=list[RecordOut])
async def list_records(
    domain_id: uuid.UUID, session: Session, principal: CurrentPrincipal
) -> list[RecordOut]:
    await _get_domain(session, domain_id, principal)
    rows = await session.scalars(
        select(DnsRecord)
        .where(DnsRecord.domain_id == domain_id)
        .order_by(DnsRecord.type, DnsRecord.name)
    )
    return [RecordOut.model_validate(r) for r in rows]


@router.post("/{domain_id}/records", response_model=RecordOut, status_code=status.HTTP_201_CREATED)
async def create_record(
    domain_id: uuid.UUID, payload: RecordIn, session: Session, principal: CurrentPrincipal
) -> RecordOut:
    await _get_domain(session, domain_id, principal)
    await _ensure_no_cname_conflict(session, domain_id, payload)
    record = DnsRecord(domain_id=domain_id, **payload.model_dump())
    session.add(record)
    await session.commit()
    return RecordOut.model_validate(record)


@router.put("/{domain_id}/records/{record_id}", response_model=RecordOut)
async def update_record(
    domain_id: uuid.UUID,
    record_id: uuid.UUID,
    payload: RecordIn,
    session: Session,
    principal: CurrentPrincipal,
) -> RecordOut:
    await _get_domain(session, domain_id, principal)
    record = await session.get(DnsRecord, record_id)
    if record is None or record.domain_id != domain_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.")
    await _ensure_no_cname_conflict(session, domain_id, payload, exclude_id=record_id)
    for field, value in payload.model_dump().items():
        setattr(record, field, value)
    await session.commit()
    return RecordOut.model_validate(record)


@router.delete("/{domain_id}/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_record(
    domain_id: uuid.UUID, record_id: uuid.UUID, session: Session, principal: CurrentPrincipal
) -> Response:
    await _get_domain(session, domain_id, principal)
    record = await session.get(DnsRecord, record_id)
    if record is None or record.domain_id != domain_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found.")
    await session.delete(record)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
