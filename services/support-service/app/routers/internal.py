"""Service-to-service endpoints (never routed by the API gateway)."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Ticket, TicketStatus

router = APIRouter(prefix="/internal/v1", include_in_schema=False)

OPEN_STATUSES = (TicketStatus.AWAITING_STAFF, TicketStatus.AWAITING_CUSTOMER)


def require_internal_token(
    request: Request, x_internal_token: Annotated[str, Header()] = ""
) -> None:
    expected = request.app.state.settings.internal_api_token
    if not expected or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Internal endpoint.")


@router.get("/stats", dependencies=[Depends(require_internal_token)])
async def stats(session: Annotated[AsyncSession, Depends(get_session)]) -> dict[str, int]:
    """Open tickets right now (the daily business summary)."""
    rows = await session.execute(
        select(Ticket.status, func.count())
        .where(Ticket.status.in_(OPEN_STATUSES))
        .group_by(Ticket.status)
    )
    counts = {str(row[0].value if hasattr(row[0], "value") else row[0]): row[1] for row in rows}
    awaiting_staff = counts.get(TicketStatus.AWAITING_STAFF.value, 0)
    awaiting_customer = counts.get(TicketStatus.AWAITING_CUSTOMER.value, 0)
    return {
        "open_tickets": awaiting_staff + awaiting_customer,
        "awaiting_staff": awaiting_staff,
        "awaiting_customer": awaiting_customer,
    }
