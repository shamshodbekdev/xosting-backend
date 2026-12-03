"""Service-to-service API (never routed by the gateway): ``X-Internal-Token`` required."""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..ispmanager import ISPManagerError
from ..models import HostingAccount
from ..plans import PlanError, fit, preset_for

router = APIRouter(prefix="/internal/v1/hosting", tags=["internal"])


def require_internal(
    request: Request, token: Annotated[str, Header(alias="X-Internal-Token")] = ""
) -> None:
    expected = request.app.state.settings.internal_api_token
    if not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Internal API only.")


Session = Annotated[AsyncSession, Depends(get_session)]


@router.get("/subscriptions/{subscription_id}/plan-fit", dependencies=[Depends(require_internal)])
async def plan_fit(
    subscription_id: uuid.UUID,
    request: Request,
    session: Session,
    plan_code: Annotated[str, Query(min_length=1, max_length=64)],
) -> dict:
    """Does the subscription's hosting account fit ``plan_code``'s limits right now?"""
    account = await session.scalar(
        select(HostingAccount).where(HostingAccount.subscription_id == subscription_id)
    )
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No hosting account for this subscription.")
    try:
        problems = await fit(request.app.state, account, plan_code)
    except PlanError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ISPManagerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Control panel is unavailable.") from exc
    return {
        "account_id": str(account.id),
        "fits": not problems,
        "problems": [p.as_dict() for p in problems],
    }


@router.get("/plans/{plan_code}", dependencies=[Depends(require_internal)])
async def plan_preset(plan_code: str, request: Request) -> dict:
    """Can accounts be created on ``plan_code``: it maps to a preset that exists in the panel.

    billing-service asks before a hosting plan goes on sale, so a paid order never lands
    on a plan the panel cannot provision.
    """
    try:
        preset = preset_for(request.app.state, plan_code)
    except PlanError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    try:
        limits = await request.app.state.ispmanager.preset_limits(preset)
    except ISPManagerError as exc:
        if "does not exist" in str(exc):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"Panel preset {preset} does not exist."
            ) from exc
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Control panel is unavailable.") from exc
    return {"plan_code": plan_code, "preset": preset, "limits": limits}
