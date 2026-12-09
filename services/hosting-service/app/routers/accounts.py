import logging
import secrets
import uuid
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from xosting_shared.security import Principal
from xosting_shared.security.fastapi import get_current_principal, require_staff

from .. import lifecycle
from ..db import get_session
from ..events import emit
from ..ispmanager import ISPManagerError
from ..models import AccountStatus, HostingAccount
from ..plans import LIMITS, PlanError, preset_for
from ..provisioning import generate_password, generate_username, provision_account
from ..schemas import (
    AccountCreate,
    AccountCreated,
    AccountOut,
    AccountUsage,
    Availability,
    Page,
    PanelLogin,
    PasswordReset,
    ResourceUsage,
)
from ..subdomains import AddressError, addresses_for, is_free_address, is_taken, suggest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/hosting/accounts", tags=["hosting accounts"])

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
Staff = Annotated[Principal, Depends(require_staff)]


async def _get_account(
    session: AsyncSession, account_id: uuid.UUID, principal: Principal
) -> HostingAccount:
    account = await session.get(HostingAccount, account_id)
    if account is None or (not principal.is_staff and str(account.user_id) != principal.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Hosting account not found.")
    return account


@router.get("", response_model=Page[AccountOut])
async def list_accounts(
    session: Session,
    principal: CurrentPrincipal,
    user_id: uuid.UUID | None = None,
    scope: Literal["all"] | None = None,
    account_status: Annotated[AccountStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AccountOut]:
    query = select(HostingAccount)
    # own accounts by default, staff included (the dashboard); staff ask for others explicitly
    if principal.is_staff and user_id:
        query = query.where(HostingAccount.user_id == user_id)
    elif not (principal.is_staff and scope == "all"):
        query = query.where(HostingAccount.user_id == uuid.UUID(principal.user_id))
    if account_status:
        query = query.where(HostingAccount.status == account_status)

    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(HostingAccount.created_at.desc()).limit(limit).offset(offset)
    )
    return Page(
        items=[AccountOut.model_validate(r) for r in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.get("/availability", response_model=Availability)
async def availability(
    domain: Annotated[str, Query(min_length=1, max_length=253)],
    request: Request,
    session: Session,
    _principal: CurrentPrincipal,
) -> Availability:
    """Can hosting be ordered for ``domain``, and which free address comes with it.

    ``domain`` is the customer's own domain (``example.uz``), a free address
    (``mysite.xosting.net``) or just the free address's name (``mysite``).
    """
    zone = request.app.state.settings.free_subdomain_zone
    raw = domain.strip().lower()
    if "." not in raw:
        raw = f"{raw}.{zone}"
    try:
        name = AccountCreate.model_validate(
            {"user_id": uuid.UUID(int=0), "plan_code": "x", "domain": raw}
        ).domain
    except ValidationError:
        free = is_free_address(raw, zone)
        return Availability(domain=raw, available=False, reason="invalid", is_free_address=free)
    free_address = is_free_address(name, zone)
    try:
        name, free = await addresses_for(session, name, zone, replace_taken=False)
    except AddressError as exc:
        alternative = None
        if exc.reason == "taken":
            alternative = await suggest(session, name.split(".")[0], zone)
        return Availability(
            domain=name,
            available=False,
            reason=exc.reason,
            free_subdomain=alternative,
            is_free_address=free_address,
        )
    if not free_address and await is_taken(session, name):
        return Availability(
            domain=name, available=False, reason="taken", free_subdomain=free, is_free_address=False
        )
    return Availability(
        domain=name, available=True, free_subdomain=free, is_free_address=free_address
    )


@router.post("", response_model=AccountCreated, status_code=status.HTTP_202_ACCEPTED)
async def create_account(
    payload: AccountCreate,
    request: Request,
    background: BackgroundTasks,
    session: Session,
    _staff: Staff,
) -> AccountCreated:
    """Register a hosting account and provision it asynchronously on ISPmanager.

    Responds with ``202 Accepted``; poll the account until ``status`` is
    ``active`` (or ``failed``). The panel password is returned exactly once.
    """
    settings = request.app.state.settings
    if payload.plan_code not in settings.hosting_plan_presets:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown hosting plan.")

    try:
        domain, free = await addresses_for(
            session, payload.domain, settings.free_subdomain_zone, replace_taken=False
        )
    except AddressError as exc:
        if exc.reason == "taken":
            raise HTTPException(status.HTTP_409_CONFLICT, "This address is taken.") from exc
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"This address cannot be used ({exc.reason})."
        ) from exc
    account = HostingAccount(
        user_id=payload.user_id,
        subscription_id=payload.subscription_id,
        plan_code=payload.plan_code,
        domain=domain,
        free_subdomain=free,
        panel_username=generate_username(domain),
        server=settings.hosting_server_name,
    )
    session.add(account)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Domain or subscription already has a hosting account."
        ) from exc

    password = generate_password()
    background.add_task(provision_account, request.app.state, account.id, password)
    return AccountCreated(
        account=AccountOut.model_validate(account),
        initial_password=password,
        panel_url=request.app.state.ispmanager.panel_url,
    )


@router.get("/{account_id}", response_model=AccountOut)
async def get_account(
    account_id: uuid.UUID, session: Session, principal: CurrentPrincipal
) -> AccountOut:
    return AccountOut.model_validate(await _get_account(session, account_id, principal))


@router.post("/{account_id}/password", response_model=PasswordReset)
async def reset_password(
    account_id: uuid.UUID, request: Request, session: Session, principal: CurrentPrincipal
) -> PasswordReset:
    account = await _get_account(session, account_id, principal)
    if account.status != AccountStatus.ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Account is not active.")
    password = generate_password()
    client = request.app.state.ispmanager
    try:
        await client.set_password(account.panel_username, password)
    except ISPManagerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Control panel is unavailable.") from exc
    await emit(
        request,
        "hosting.password_reset",
        user_id=str(account.user_id),
        payload={"account_id": str(account.id), "domain": account.domain},
    )
    return PasswordReset(password=password, panel_url=client.panel_url)


@router.get("/{account_id}/usage", response_model=AccountUsage)
async def account_usage(
    account_id: uuid.UUID, request: Request, session: Session, principal: CurrentPrincipal
) -> AccountUsage:
    """What the account uses now (disk in MB, sites, mailboxes, databases...) and its limits."""
    account = await _get_account(session, account_id, principal)
    if account.status not in (AccountStatus.ACTIVE, AccountStatus.SUSPENDED):
        raise HTTPException(status.HTTP_409_CONFLICT, f"The account is {account.status}.")
    client = request.app.state.ispmanager
    try:
        used = await client.usage(account.panel_username)
        limits = await client.preset_limits(preset_for(request.app.state, account.plan_code))
    except PlanError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ISPManagerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Control panel is unavailable.") from exc
    resources = []
    for resource, key in LIMITS.items():
        raw = limits.get(key, "")
        resources.append(
            ResourceUsage(
                resource=resource,
                used=used.get(resource, 0),
                limit=int(float(raw)) if raw not in ("", None) else None,
            )
        )
    return AccountUsage(account_id=account.id, resources=resources)


@router.post("/{account_id}/login", response_model=PanelLogin)
async def panel_login(
    account_id: uuid.UUID, request: Request, session: Session, principal: CurrentPrincipal
) -> PanelLogin:
    """A link that opens the control panel signed in as the account (one click, no password).

    The key is random, single-use and never stored here; the panel forgets it after use.
    """
    account = await _get_account(session, account_id, principal)
    if account.status != AccountStatus.ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, f"The account is {account.status}.")
    key = secrets.token_hex(32)
    try:
        await request.app.state.ispmanager.new_session_key(account.panel_username, key)
    except ISPManagerError as exc:
        logger.warning(
            "panel login key failed", extra={"account_id": str(account.id), "error": str(exc)}
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Control panel is unavailable.") from exc
    logger.info(
        "panel login issued",
        extra={"account_id": str(account.id), "by_staff": principal.is_staff},
    )
    settings = request.app.state.settings
    base = (settings.panel_public_url or settings.ispmanager_url).rstrip("/")
    query = urlencode({"func": "auth", "username": account.panel_username, "key": key})
    return PanelLogin(url=f"{base}/ispmgr?{query}")


async def _transition(
    request: Request, session: AsyncSession, account: HostingAccount, target: AccountStatus
) -> AccountOut:
    try:
        account = await lifecycle.transition(request.app.state, session, account, target)
    except lifecycle.InvalidTransition as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ISPManagerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Control panel error: {exc}") from exc
    return AccountOut.model_validate(account)


@router.post("/{account_id}/suspend", response_model=AccountOut)
async def suspend_account(
    account_id: uuid.UUID, request: Request, session: Session, staff: Staff
) -> AccountOut:
    account = await _get_account(session, account_id, staff)
    return await _transition(request, session, account, AccountStatus.SUSPENDED)


@router.post("/{account_id}/resume", response_model=AccountOut)
async def resume_account(
    account_id: uuid.UUID, request: Request, session: Session, staff: Staff
) -> AccountOut:
    account = await _get_account(session, account_id, staff)
    return await _transition(request, session, account, AccountStatus.ACTIVE)


@router.delete("/{account_id}", response_model=AccountOut)
async def terminate_account(
    account_id: uuid.UUID, request: Request, session: Session, staff: Staff
) -> AccountOut:
    account = await _get_account(session, account_id, staff)
    return await _transition(request, session, account, AccountStatus.TERMINATED)
