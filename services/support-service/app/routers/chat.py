"""Website chat: visitors write from xosting.net, operators answer from admin.xosting.net.

Visitors (no account needed)::

    GET  /api/v1/support/chat/public/status                    is an operator online?
    POST /api/v1/support/chat/public/sessions                  start: name, phone, first message
    GET  /api/v1/support/chat/public/sessions/{id}?after=...   new messages (X-Chat-Token)
    POST /api/v1/support/chat/public/sessions/{id}/messages    write (X-Chat-Token)

A session is opened with a random secret returned once; the browser keeps it and sends it
as ``X-Chat-Token``. Only its sha256 is stored.

Operators (staff JWT)::

    PUT   /api/v1/support/chat/staff/presence        {"online": true, "name": "..."} heartbeat
    GET   /api/v1/support/chat/staff/presence
    GET   /api/v1/support/chat/staff/sessions?status=open|closed|all
    GET   /api/v1/support/chat/staff/sessions/{id}   marks the conversation read
    POST  /api/v1/support/chat/staff/sessions/{id}/messages
    PATCH /api/v1/support/chat/staff/sessions/{id}   {"status": "closed" | "open"}

An operator is online while the admin panel keeps sending the presence heartbeat (it
expires ``chat_presence_ttl_seconds`` after the last one), so the website never shows
"online" for a closed tab.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from xosting_shared.security import Principal
from xosting_shared.security.fastapi import get_current_principal

from ..db import get_session, utcnow
from ..models import ChatMessage, ChatSession, ChatStatus

PRESENCE_PREFIX = "support:chat:presence:"
public = APIRouter(prefix="/api/v1/support/chat/public", tags=["website chat"])
staff = APIRouter(prefix="/api/v1/support/chat/staff", tags=["website chat (staff)"])

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
ChatToken = Annotated[str, Header(alias="X-Chat-Token", min_length=20, max_length=100)]


# ------------------------------------------------------------------ schemas ---


class ChatMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    author: str
    staff_name: str
    body: str
    created_at: datetime


class StatusOut(BaseModel):
    online: bool
    operators: int


class StartIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=7, max_length=24)
    message: str = Field(min_length=1, max_length=2000)
    locale: str = Field(default="uz", max_length=8)
    page: str = Field(default="", max_length=300)
    # honeypot: people never see this field, bots fill it in
    website: str = Field(default="", max_length=200)

    @field_validator("name", "message")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        digits = re.sub(r"\D", "", value)
        if not 9 <= len(digits) <= 15:
            raise ValueError("phone number is invalid")
        return "+" + digits if len(digits) > 9 else "+998" + digits


class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class VisitorSessionOut(BaseModel):
    id: uuid.UUID
    status: ChatStatus
    online: bool
    messages: list[ChatMessageOut]


class StartOut(VisitorSessionOut):
    token: str


class PresenceIn(BaseModel):
    online: bool
    name: str = Field(default="", max_length=80)


class PresenceOut(BaseModel):
    online: bool
    operators: int


class StaffSessionOut(BaseModel):
    id: uuid.UUID
    visitor_name: str
    visitor_phone: str
    status: ChatStatus
    locale: str
    page: str
    created_at: datetime
    last_message_at: datetime | None
    last_message: ChatMessageOut | None = None
    unread: int = 0


class StaffSessionDetail(StaffSessionOut):
    ip: str
    user_agent: str
    messages: list[ChatMessageOut]


class StaffSessionUpdate(BaseModel):
    status: ChatStatus


# ----------------------------------------------------------------- helpers ---


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _client_ip(request: Request) -> str:
    # the gateway sets X-Real-IP to the address it saw (see api-gateway proxy)
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    return ip[:45]


async def _operators(request: Request) -> int:
    redis = request.app.state.redis
    count = 0
    async for _ in redis.scan_iter(match=f"{PRESENCE_PREFIX}*", count=100):
        count += 1
    return count


async def _limited(request: Request, key: str, limit: int, window: int) -> bool:
    """True once ``key`` was hit more than ``limit`` times in ``window`` seconds."""
    redis = request.app.state.redis
    full = f"support:chat:limit:{key}"
    hits = await redis.incr(full)
    if hits == 1:
        await redis.expire(full, window)
    return hits > limit


async def _visitor_session(session: AsyncSession, chat_id: uuid.UUID, token: str) -> ChatSession:
    chat = await session.get(ChatSession, chat_id)
    if chat is None or not hmac.compare_digest(chat.token_hash, _hash(token)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found.")
    return chat


async def _messages(
    session: AsyncSession, chat_id: uuid.UUID, after: datetime | None = None
) -> list[ChatMessage]:
    query = select(ChatMessage).where(ChatMessage.session_id == chat_id)
    if after is not None:
        query = query.where(ChatMessage.created_at > after)
    return list(await session.scalars(query.order_by(ChatMessage.created_at, ChatMessage.id)))


def _add(chat: ChatSession, message: ChatMessage) -> None:
    now = utcnow()
    message.created_at = now
    message.session_id = chat.id
    chat.last_message_at = now
    if message.author == "visitor":
        chat.last_visitor_message_at = now


def _require_staff(principal: Principal) -> None:
    if not principal.is_staff:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff only.")


# ------------------------------------------------------------------ visitor ---


@public.get("/status", response_model=StatusOut)
async def chat_status(request: Request) -> StatusOut:
    operators = await _operators(request)
    return StatusOut(online=operators > 0, operators=operators)


@public.post("/sessions", response_model=StartOut, status_code=status.HTTP_201_CREATED)
async def start_chat(payload: StartIn, request: Request, session: Session) -> StartOut:
    settings = request.app.state.settings
    ip = _client_ip(request)
    if payload.website:  # a bot filled the hidden field
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Could not start the chat.")
    if await _limited(request, f"ip:{ip}", settings.chat_sessions_per_ip_per_hour, 3600):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many chats from this address. Try later."
        )
    token = secrets.token_urlsafe(32)
    chat = ChatSession(
        token_hash=_hash(token),
        visitor_name=payload.name,
        visitor_phone=payload.phone,
        locale=payload.locale or "uz",
        page=payload.page,
        ip=ip,
        user_agent=request.headers.get("user-agent", "")[:300],
    )
    session.add(chat)
    await session.flush()
    message = ChatMessage(author="visitor", body=payload.message)
    _add(chat, message)
    session.add(message)
    await session.commit()
    operators = await _operators(request)
    return StartOut(
        id=chat.id,
        token=token,
        status=chat.status,
        online=operators > 0,
        messages=[ChatMessageOut.model_validate(message)],
    )


@public.get("/sessions/{chat_id}", response_model=VisitorSessionOut)
async def visitor_poll(
    chat_id: uuid.UUID,
    request: Request,
    session: Session,
    token: ChatToken,
    after: Annotated[datetime | None, Query()] = None,
) -> VisitorSessionOut:
    chat = await _visitor_session(session, chat_id, token)
    messages = await _messages(session, chat.id, after)
    return VisitorSessionOut(
        id=chat.id,
        status=chat.status,
        online=await _operators(request) > 0,
        messages=[ChatMessageOut.model_validate(m) for m in messages],
    )


@public.post(
    "/sessions/{chat_id}/messages",
    response_model=ChatMessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def visitor_message(
    chat_id: uuid.UUID, payload: MessageIn, request: Request, session: Session, token: ChatToken
) -> ChatMessageOut:
    settings = request.app.state.settings
    chat = await _visitor_session(session, chat_id, token)
    if await _limited(
        request, f"chat:{chat.id}", settings.chat_messages_per_session_per_10min, 600
    ):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many messages. Slow down.")
    message = ChatMessage(author="visitor", body=payload.body)
    _add(chat, message)
    chat.status = ChatStatus.OPEN  # writing again reopens a closed conversation
    session.add(message)
    await session.commit()
    return ChatMessageOut.model_validate(message)


# ------------------------------------------------------------------- staff ---


@staff.put("/presence", response_model=PresenceOut)
async def set_presence(
    payload: PresenceIn, request: Request, principal: CurrentPrincipal
) -> PresenceOut:
    _require_staff(principal)
    redis = request.app.state.redis
    key = f"{PRESENCE_PREFIX}{principal.user_id}"
    if payload.online:
        name = payload.name.strip() or (principal.email or "").split("@")[0] or "Operator"
        await redis.set(key, name, ex=request.app.state.settings.chat_presence_ttl_seconds)
    else:
        await redis.delete(key)
    return PresenceOut(online=payload.online, operators=await _operators(request))


@staff.get("/presence", response_model=PresenceOut)
async def get_presence(request: Request, principal: CurrentPrincipal) -> PresenceOut:
    _require_staff(principal)
    online = bool(await request.app.state.redis.exists(f"{PRESENCE_PREFIX}{principal.user_id}"))
    return PresenceOut(online=online, operators=await _operators(request))


@staff.get("/sessions", response_model=list[StaffSessionOut])
async def staff_sessions(
    session: Session,
    principal: CurrentPrincipal,
    chat_status: Annotated[Literal["open", "closed", "all"], Query(alias="status")] = "open",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[StaffSessionOut]:
    _require_staff(principal)
    query = select(ChatSession).order_by(
        func.coalesce(ChatSession.last_message_at, ChatSession.created_at).desc()
    )
    if chat_status != "all":
        query = query.where(ChatSession.status == ChatStatus(chat_status))
    chats = list(await session.scalars(query.limit(limit)))
    if not chats:
        return []
    ids = [c.id for c in chats]

    unread_rows = await session.execute(
        select(ChatMessage.session_id, func.count())
        .join(ChatSession, ChatSession.id == ChatMessage.session_id)
        .where(
            ChatMessage.session_id.in_(ids),
            ChatMessage.author == "visitor",
            or_(
                ChatSession.staff_read_at.is_(None),
                ChatMessage.created_at > ChatSession.staff_read_at,
            ),
        )
        .group_by(ChatMessage.session_id)
    )
    unread = dict(unread_rows.all())

    latest = (
        select(ChatMessage.session_id, func.max(ChatMessage.created_at).label("at"))
        .where(ChatMessage.session_id.in_(ids))
        .group_by(ChatMessage.session_id)
        .subquery()
    )
    last_rows = await session.scalars(
        select(ChatMessage).join(
            latest,
            and_(
                ChatMessage.session_id == latest.c.session_id, ChatMessage.created_at == latest.c.at
            ),
        )
    )
    last = {m.session_id: m for m in last_rows}

    return [
        StaffSessionOut.model_validate(c, from_attributes=True).model_copy(
            update={
                "unread": unread.get(c.id, 0),
                "last_message": ChatMessageOut.model_validate(last[c.id]) if c.id in last else None,
            }
        )
        for c in chats
    ]


async def _staff_chat(session: AsyncSession, chat_id: uuid.UUID) -> ChatSession:
    chat = await session.get(ChatSession, chat_id)
    if chat is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found.")
    return chat


@staff.get("/sessions/{chat_id}", response_model=StaffSessionDetail)
async def staff_session(
    chat_id: uuid.UUID, session: Session, principal: CurrentPrincipal
) -> StaffSessionDetail:
    _require_staff(principal)
    chat = await _staff_chat(session, chat_id)
    messages = await _messages(session, chat.id)
    chat.staff_read_at = utcnow()
    await session.commit()
    return StaffSessionDetail(
        **StaffSessionOut.model_validate(chat, from_attributes=True).model_dump(),
        ip=chat.ip,
        user_agent=chat.user_agent,
        messages=[ChatMessageOut.model_validate(m) for m in messages],
    )


@staff.post(
    "/sessions/{chat_id}/messages",
    response_model=ChatMessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def staff_message(
    chat_id: uuid.UUID,
    payload: MessageIn,
    request: Request,
    session: Session,
    principal: CurrentPrincipal,
) -> ChatMessageOut:
    _require_staff(principal)
    chat = await _staff_chat(session, chat_id)
    name = await request.app.state.redis.get(f"{PRESENCE_PREFIX}{principal.user_id}")
    if isinstance(name, bytes):
        name = name.decode()
    message = ChatMessage(
        author="staff",
        staff_id=uuid.UUID(principal.user_id),
        staff_name=(name or "").strip() or "Operator",
        body=payload.body,
    )
    _add(chat, message)
    chat.status = ChatStatus.OPEN
    chat.staff_read_at = message.created_at
    session.add(message)
    await session.commit()
    return ChatMessageOut.model_validate(message)


@staff.patch("/sessions/{chat_id}", response_model=StaffSessionOut)
async def staff_update(
    chat_id: uuid.UUID, payload: StaffSessionUpdate, session: Session, principal: CurrentPrincipal
) -> StaffSessionOut:
    _require_staff(principal)
    chat = await _staff_chat(session, chat_id)
    chat.status = payload.status
    chat.staff_read_at = utcnow()
    await session.commit()
    return StaffSessionOut.model_validate(chat, from_attributes=True)
