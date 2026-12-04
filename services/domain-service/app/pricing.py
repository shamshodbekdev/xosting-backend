"""Domain prices: registrar cost (USD) x exchange rate x markup, rounded up, in UZS.

* The exchange rate is the Central Bank of Uzbekistan's official USD rate (refreshed by
  the worker) unless staff fixed a rate by hand.
* The markup is ``PricingSettings.markup_percent`` (15 % by default) or the zone's own
  ``TldPrice.markup_percent``.
* A price typed by staff (``TldPrice.manual_*``) always wins; zones sold by hand
  (provider "manual", e.g. .uz) are priced only that way.

After every change the sellable price list is published to Redis
(:data:`PRICES_KEY`). billing-service reads it, so invoices match the quotes.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import ROUND_CEILING, Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import utcnow
from .models import PricingSettings, Provider, TldPrice
from .registrar_api import RegistrarAPI

logger = logging.getLogger(__name__)

PRICES_KEY = "xosting:domain-prices"
OPS = ("register", "renew", "transfer")
CBU_URL = "https://cbu.uz/uz/arkhiv-kursov-valyut/json/USD/"

# Zones switched on when they first appear in the registrar's list (staff can change it).
DEFAULT_ENABLED = (
    "com",
    "net",
    "org",
    "io",
    "co",
    "me",
    "info",
    "biz",
    "xyz",
    "online",
    "site",
    "store",
    "tech",
    "app",
    "dev",
    "pro",
    "shop",
    "club",
    "space",
    "website",
    "live",
    "cloud",
    "ai",
    "academy",
    "agency",
    "blog",
    "studio",
    "digital",
    "world",
    "life",
    "today",
    "news",
    "top",
    "icu",
    "fun",
    "host",
    "page",
    "games",
    "group",
    "company",
    "email",
    "solutions",
    "network",
    "media",
    "design",
    "art",
    "one",
    "best",
    "link",
    "click",
    "us",
    "cc",
    "tv",
    "ru",
    "eu",
    "de",
    "uk",
    "co.uk",
    "kz",
    "in",
)
# Zones the registrar does not sell; staff registers them with a local registry.
# zones seeded as "sold by hand" on start-up (none: .uz is not sold)
MANUAL_ZONES: dict[str, Decimal] = {}


async def get_settings_row(session: AsyncSession) -> PricingSettings:
    row = await session.get(PricingSettings, 1)
    if row is None:
        row = PricingSettings(id=1, company_contact={})
        session.add(row)
        await session.flush()
    return row


def whole(value) -> Decimal | None:
    """A so'm amount as a plain integer Decimal (PostgreSQL may give 6E+4)."""
    return None if value is None else Decimal(int(Decimal(value)))


def effective_rate(settings: PricingSettings) -> Decimal | None:
    if settings.rate_mode == "manual" and settings.manual_rate:
        return Decimal(settings.manual_rate)
    return Decimal(settings.cbu_rate) if settings.cbu_rate else None


def sell_price(
    cost_usd: Decimal | None, rate: Decimal | None, markup: Decimal, round_to: int
) -> Decimal | None:
    """cost x rate x (1 + markup %), rounded UP to ``round_to`` so'm."""
    if cost_usd is None or rate is None or cost_usd <= 0:
        return None
    raw = Decimal(cost_usd) * Decimal(rate) * (Decimal(1) + Decimal(markup) / Decimal(100))
    step = Decimal(max(int(round_to), 1))
    return (raw / step).to_integral_value(rounding=ROUND_CEILING) * step


def compute(row: TldPrice, settings: PricingSettings) -> dict[str, Decimal | None]:
    rate = effective_rate(settings)
    markup = row.markup_percent if row.markup_percent is not None else settings.markup_percent
    out: dict[str, Decimal | None] = {}
    for op in OPS:
        manual = getattr(row, f"manual_{op}")
        if manual is not None:
            out[op] = whole(manual)
        elif row.provider == Provider.MANUAL:
            out[op] = None
        else:
            out[op] = sell_price(getattr(row, f"cost_{op}"), rate, markup, settings.round_to)
    # a zone sold by hand with only a registration price renews/transfers at that price
    if row.provider == Provider.MANUAL and out["register"] is not None:
        out["renew"] = out["renew"] or out["register"]
        out["transfer"] = out["transfer"] or out["register"]
    return out


def sellable(row: TldPrice) -> bool:
    return bool(row.enabled and row.price_register)


async def recompute(session: AsyncSession) -> int:
    """Refresh every zone's selling prices from costs, rate and markup."""
    settings = await get_settings_row(session)
    rows = (await session.scalars(select(TldPrice))).all()
    for row in rows:
        for op, value in compute(row, settings).items():
            setattr(row, f"price_{op}", value)
    await session.flush()
    return len(rows)


def fallback_zones(rows, fallback: dict[str, Decimal] | None) -> dict[str, Decimal]:
    """Zones of the static list (TLD_PRICES) with no catalogue row yet: still sold at that
    price, so nothing disappears from sale before the registrar's prices arrive."""
    # a row decides once it has a price or staff switched the zone off
    known = {row.tld for row in rows if sellable(row) or not row.enabled}
    return {tld: Decimal(p) for tld, p in (fallback or {}).items() if tld not in known}


async def publish(session: AsyncSession, redis, fallback: dict[str, Decimal] | None = None) -> dict:
    """Write the sellable price list to Redis for billing-service (and quick reads)."""
    rows = (
        await session.scalars(select(TldPrice).order_by(TldPrice.sort_order, TldPrice.tld))
    ).all()
    tlds = {
        row.tld: {
            "register": str(whole(row.price_register)),
            "renew": str(whole(row.price_renew or row.price_register)),
            "transfer": str(whole(row.price_transfer)) if row.price_transfer else None,
            "provider": row.provider,
        }
        for row in rows
        if sellable(row)
    }
    for tld, price in fallback_zones(rows, fallback).items():
        tlds[tld] = {
            "register": str(price),
            "renew": str(price),
            "transfer": str(price),
            "provider": Provider.AUTO,
        }

    doc = {"updated_at": utcnow().isoformat(), "currency": "UZS", "tlds": tlds}
    if redis is not None:
        await redis.set(PRICES_KEY, json.dumps(doc))
    return doc


async def ensure_manual_zones(session: AsyncSession) -> None:
    for tld, price in MANUAL_ZONES.items():
        if await session.get(TldPrice, tld) is None:
            session.add(
                TldPrice(
                    tld=tld,
                    provider=Provider.MANUAL,
                    enabled=True,
                    sort_order=0,
                    manual_register=price,
                    manual_renew=price,
                    manual_transfer=price,
                )
            )
    await session.flush()


async def fetch_cbu_rate(client: httpx.AsyncClient | None = None) -> tuple[Decimal, str]:
    own = client is None
    client = client or httpx.AsyncClient(timeout=15)
    try:
        response = await client.get(CBU_URL)
        response.raise_for_status()
        item = response.json()[0]
        rate = Decimal(str(item["Rate"])) / Decimal(str(item.get("Nominal") or 1))
        if not Decimal(1000) < rate < Decimal(100000):
            raise ValueError(f"implausible USD rate {rate}")
        return rate.quantize(Decimal("0.01")), str(item.get("Date") or "")
    finally:
        if own:
            await client.aclose()


async def sync(
    session: AsyncSession,
    redis,
    api: RegistrarAPI,
    *,
    fallback: dict[str, Decimal] | None = None,
    cbu: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict:
    """Refresh the exchange rate and registrar costs, recompute and publish prices.

    A failing source keeps the last known values: prices never drop to "not for sale"
    because a remote service was briefly down.
    """
    now = now or utcnow()
    settings = await get_settings_row(session)
    errors: list[str] = []
    stats = {"zones": 0, "new": 0}

    try:
        settings.cbu_rate, settings.cbu_rate_date = await fetch_cbu_rate(cbu)
    except Exception as exc:  # noqa: BLE001 - keep the previous rate
        errors.append(f"exchange rate: {exc}")

    await ensure_manual_zones(session)
    if api.configured:
        try:
            costs = await api.tld_prices()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"registrar prices: {exc}")
            costs = []
        existing = {row.tld: row for row in (await session.scalars(select(TldPrice))).all()}
        for cost in costs:
            row = existing.get(cost.tld)
            if row is None:
                order = DEFAULT_ENABLED.index(cost.tld) + 1 if cost.tld in DEFAULT_ENABLED else 1000
                row = TldPrice(
                    tld=cost.tld,
                    provider=Provider.AUTO,
                    enabled=cost.tld in DEFAULT_ENABLED and cost.register is not None,
                    sort_order=order,
                )
                session.add(row)
                existing[cost.tld] = row
                stats["new"] += 1
            if row.provider == Provider.MANUAL:
                continue
            row.cost_register, row.cost_renew, row.cost_transfer = (
                cost.register,
                cost.renew,
                cost.transfer,
            )
            row.cost_synced_at = now
        stats["zones"] = len(costs)
    else:
        errors.append("registrar API is not connected")

    settings.last_sync_at = now
    settings.last_sync_error = "; ".join(errors) or None
    settings.sync_requested = False
    await session.flush()
    await recompute(session)
    doc = await publish(session, redis, fallback)
    await session.commit()
    stats["sellable"] = len(doc["tlds"])
    logger.info("domain prices synced", extra={**stats, "errors": len(errors)})
    return stats


def zone_of(name: str, zones: set[str]) -> str | None:
    """The longest sold zone ``name`` ends with (``example.co.uk`` -> ``co.uk``)."""
    labels = name.split(".")
    for i in range(1, len(labels)):
        candidate = ".".join(labels[i:])
        if candidate in zones:
            return candidate
    return None
