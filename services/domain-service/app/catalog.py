"""What can be bought: sellable zones with prices, and availability of names.

Availability comes from the registrar (bulk, cached) when it is connected; zones sold by
hand and a disconnected registrar fall back to RDAP. Answers are cached in Redis for
``SEARCH_CACHE_SECONDS`` so a burst of searches stays inside the registrar's limits.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Domain, DomainStatus, Provider, TldPrice
from .pricing import MANUAL_ZONES, fallback_zones, sellable, whole, zone_of
from .rdap import Availability
from .registrar_api import RegistrarError
from .validation import InvalidDomain, normalise_domain

logger = logging.getLogger(__name__)

# statuses of our own rows that make a name unavailable to anyone else
HELD_STATUSES = (
    DomainStatus.ACTIVE,
    DomainStatus.PENDING_REGISTRATION,
    DomainStatus.PENDING_TRANSFER,
    DomainStatus.SUSPENDED,
)


@dataclass(frozen=True)
class Zone:
    tld: str
    provider: str
    register: Decimal
    renew: Decimal
    transfer: Decimal | None
    sort_order: int


async def zones(session: AsyncSession, fallback: dict[str, Decimal]) -> dict[str, Zone]:
    """Sellable zones, cheapest first within the configured order."""
    rows = (
        await session.scalars(select(TldPrice).order_by(TldPrice.sort_order, TldPrice.tld))
    ).all()
    out = {
        row.tld: Zone(
            tld=row.tld,
            provider=row.provider,
            register=whole(row.price_register),
            renew=whole(row.price_renew or row.price_register),
            transfer=whole(row.price_transfer),
            sort_order=row.sort_order,
        )
        for row in rows
        if sellable(row)
    }
    for tld, price in fallback_zones(rows, fallback).items():  # not synced yet
        provider = Provider.MANUAL if tld in MANUAL_ZONES else Provider.AUTO
        out[tld] = Zone(tld, provider, whole(price), whole(price), whole(price), 900)
    return out


class OrderError(ValueError):
    """The name cannot be ordered; the message is safe to show customers."""


def split(raw: str, known: dict[str, Zone]) -> tuple[str, Zone]:
    """``raw`` -> (registrable name, its zone). Subdomains are refused."""
    try:
        name = normalise_domain(raw)
    except InvalidDomain as exc:
        raise OrderError(str(exc)) from exc
    tld = zone_of(name, set(known))
    if tld is None:
        raise OrderError(f".{name.rsplit('.', 1)[-1]} is not supported.")
    label = name[: -len(tld) - 1]
    if "." in label:
        raise OrderError("Only a second-level name can be registered (example.com).")
    return name, known[tld]


async def _cached(redis, key: str) -> str | None:
    try:
        value = await redis.get(key)
    except RedisError:
        return None
    return value.decode() if value else None


async def _cache(redis, key: str, value: str, seconds: int) -> None:
    try:
        await redis.set(key, value, ex=seconds)
    except RedisError:
        logger.warning("availability cache unavailable")


async def check(state, session: AsyncSession, names: list[tuple[str, Zone]]) -> dict[str, str]:
    """``{name: available|taken|premium|unknown}`` for up to 20 names."""
    settings, redis = state.settings, state.redis
    result: dict[str, str] = {}
    ours = set(
        await session.scalars(
            select(Domain.name).where(
                Domain.name.in_([n for n, _ in names]), Domain.status.in_(HELD_STATUSES)
            )
        )
    )
    ask_registrar: list[str] = []
    ask_rdap: list[str] = []
    for name, zone in names:
        if name in ours:
            result[name] = "taken"
            continue
        cached = await _cached(redis, f"domain-service:availability:{name}")
        if cached:
            result[name] = cached
            continue
        api = getattr(state, "registrar", None)
        if zone.provider == Provider.AUTO and api is not None and api.configured:
            ask_registrar.append(name)
        else:
            ask_rdap.append(name)

    if ask_registrar:
        try:
            answers = await state.registrar.available(ask_registrar)
        except RegistrarError as exc:
            logger.warning("registrar availability failed", extra={"error": str(exc)})
            answers = {}
            ask_rdap += ask_registrar
        for name in ask_registrar:
            status = answers.get(name)
            if status in ("available", "taken", "premium"):
                result[name] = status
                await _cache(
                    redis,
                    f"domain-service:availability:{name}",
                    status,
                    settings.search_cache_seconds,
                )
            elif status == "unsupported":
                result[name] = "unknown"

    for name in ask_rdap:
        if name in result:
            continue
        answer = await state.rdap.lookup(name)
        result[name] = {
            Availability.AVAILABLE: "available",
            Availability.TAKEN: "taken",
        }.get(answer, "unknown")
        if answer != Availability.UNKNOWN:
            await _cache(
                redis,
                f"domain-service:availability:{name}",
                result[name],
                settings.availability_cache_seconds,
            )
    return result
