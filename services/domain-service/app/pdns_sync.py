"""Publish customer DNS zones from domain_db to a PowerDNS authoritative server.

Run as a long-lived worker next to domain-service::

    python -m app.pdns_sync

Every ``PDNS_SYNC_INTERVAL_SECONDS`` the worker reconciles PowerDNS with the
database through the PowerDNS HTTP API:

* domains in a served status get a Native zone whose NS set is
  ``DEFAULT_NAMESERVERS`` and whose other RRsets mirror ``dns_records``;
* zones created by this worker (``account`` = :data:`MANAGED_ACCOUNT`) whose
  domain is gone or no longer served are deleted;
* zones created by anyone else (e.g. the platform's own ``xosting.net`` zone)
  are never modified.

Reconciliation is idempotent: only RRsets that differ are sent, so a quiet
database causes no PowerDNS writes and no SOA serial bumps.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from .config import Settings, get_settings
from .db import create_engine, create_sessionmaker
from .models import DnsRecord, Domain, DomainStatus

logger = logging.getLogger("domain-service.pdns-sync")

MANAGED_ACCOUNT = "xosting-domain-service"
SERVED_STATUSES = (DomainStatus.ACTIVE, DomainStatus.PENDING_REGISTRATION)
TXT_CHUNK = 255

RRsetKey = tuple[str, str]  # (absolute owner name, record type)
RRset = tuple[int, tuple[str, ...]]  # (ttl, sorted record contents)


def absolute(hostname: str) -> str:
    """``mail.example.com`` -> ``mail.example.com.`` (``.`` stays the root)."""
    hostname = hostname.strip().lower()
    return hostname if hostname.endswith(".") else f"{hostname}."


def zone_name(domain: str) -> str:
    return absolute(domain)


def owner_name(record_name: str, zone: str) -> str:
    """Record names are relative to the zone; ``@`` is the apex."""
    name = record_name.strip().lower().rstrip(".")
    return zone if name in ("", "@") else f"{name}.{zone}"


def quote_txt(value: str) -> str:
    """Render TXT data as one or more quoted <character-string>s (RFC 1035 §3.3.14)."""
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value  # already in presentation format
    chunks = [value[i : i + TXT_CHUNK] for i in range(0, len(value), TXT_CHUNK)] or [""]
    escaped = (c.replace("\\", "\\\\").replace('"', '\\"') for c in chunks)
    return " ".join(f'"{c}"' for c in escaped)


def record_content(record: DnsRecord) -> str:
    content = record.content.strip()
    match str(record.type):
        case "CNAME" | "NS":
            return absolute(content)
        case "MX":
            return f"{record.priority} {absolute(content)}"
        case "SRV":
            weight, port, target = content.split()
            return f"{record.priority} {weight} {port} {absolute(target)}"
        case "TXT":
            return quote_txt(content)
        case _:  # A, AAAA, CAA are already in presentation format
            return content


def desired_rrsets(domain: Domain) -> dict[RRsetKey, RRset]:
    """RRsets the zone should hold, excluding SOA and the apex NS set."""
    zone = zone_name(domain.name)
    grouped: dict[RRsetKey, tuple[int, set[str]]] = {}
    for record in domain.records:
        rtype = str(record.type)
        owner = owner_name(record.name, zone)
        if rtype == "NS" and owner == zone:
            continue  # the apex NS set is ours (DEFAULT_NAMESERVERS)
        ttl, contents = grouped.get((owner, rtype), (record.ttl, set()))
        contents.add(record_content(record))
        grouped[(owner, rtype)] = (min(ttl, record.ttl), contents)
    return {key: (ttl, tuple(sorted(contents))) for key, (ttl, contents) in grouped.items()}


def current_rrsets(zone: str, rrsets: Iterable[dict]) -> dict[RRsetKey, RRset]:
    """Comparable view of a PowerDNS zone, excluding SOA and the apex NS set."""
    result: dict[RRsetKey, RRset] = {}
    for rrset in rrsets:
        name, rtype = rrset["name"], rrset["type"]
        if rtype == "SOA" or (rtype == "NS" and name == zone):
            continue
        contents = tuple(sorted(r["content"] for r in rrset.get("records", [])))
        result[(name, rtype)] = (int(rrset.get("ttl", 0)), contents)
    return result


def rrset_patch(desired: dict[RRsetKey, RRset], current: dict[RRsetKey, RRset]) -> list[dict]:
    """PowerDNS PATCH body entries that turn ``current`` into ``desired``."""
    changes: list[dict] = []
    for (name, rtype), (ttl, contents) in sorted(desired.items()):
        if current.get((name, rtype)) != (ttl, contents):
            changes.append(
                {
                    "name": name,
                    "type": rtype,
                    "ttl": ttl,
                    "changetype": "REPLACE",
                    "records": [{"content": c, "disabled": False} for c in contents],
                }
            )
    for name, rtype in sorted(current.keys() - desired.keys()):
        changes.append({"name": name, "type": rtype, "changetype": "DELETE"})
    return changes


class PowerDNS:
    """Minimal client for the PowerDNS Authoritative HTTP API (v1)."""

    def __init__(self, client: httpx.AsyncClient, server_id: str = "localhost") -> None:
        self._client = client
        self._base = f"/api/v1/servers/{server_id}"

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        response = await self._client.request(method, f"{self._base}{path}", **kwargs)
        if response.is_error:
            raise httpx.HTTPStatusError(
                f"PowerDNS {method} {path} -> {response.status_code}: {response.text[:300]}",
                request=response.request,
                response=response,
            )
        return response

    @staticmethod
    def _zone_path(zone_id: str) -> str:
        return f"/zones/{quote(zone_id, safe='')}"

    async def list_zones(self) -> list[dict]:
        return (await self._request("GET", "/zones")).json()

    async def get_zone(self, zone_id: str) -> dict:
        return (await self._request("GET", self._zone_path(zone_id))).json()

    async def create_zone(self, zone: str, nameservers: list[str], rrsets: list[dict]) -> None:
        body = {
            "name": zone,
            "kind": "Native",
            "account": MANAGED_ACCOUNT,
            "soa_edit_api": "DEFAULT",
            "nameservers": nameservers,
            "rrsets": rrsets,
        }
        await self._request("POST", "/zones", json=body)

    async def patch_zone(self, zone_id: str, rrsets: list[dict]) -> None:
        await self._request("PATCH", self._zone_path(zone_id), json={"rrsets": rrsets})

    async def delete_zone(self, zone_id: str) -> None:
        await self._request("DELETE", self._zone_path(zone_id))


@dataclass
class SyncResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"{label}={','.join(zones)}"
            for label, zones in (
                ("created", self.created),
                ("updated", self.updated),
                ("deleted", self.deleted),
                ("failed", self.failed),
            )
            if zones
        ]
        return " ".join(parts) or "no changes"

    @property
    def changed(self) -> bool:
        return bool(self.created or self.updated or self.deleted or self.failed)


async def load_served_domains(session: AsyncSession) -> list[Domain]:
    stmt = (
        select(Domain)
        .where(Domain.status.in_(SERVED_STATUSES))
        .options(selectinload(Domain.records))
        .order_by(Domain.name)
    )
    return list((await session.scalars(stmt)).all())


async def sync_once(
    sessionmaker: async_sessionmaker[AsyncSession], pdns: PowerDNS, nameservers: list[str]
) -> SyncResult:
    async with sessionmaker() as session:
        domains = await load_served_domains(session)
    desired = {zone_name(d.name): desired_rrsets(d) for d in domains}
    ns = [absolute(n) for n in nameservers]
    existing = {z["name"]: z for z in await pdns.list_zones()}
    result = SyncResult()

    for zone, rrsets in desired.items():
        try:
            if zone not in existing:
                await pdns.create_zone(zone, ns, rrset_patch(rrsets, {}))
                result.created.append(zone)
                continue
            info = existing[zone]
            if info.get("account") != MANAGED_ACCOUNT:
                result.skipped.append(zone)  # not ours: never touch it
                continue
            full = await pdns.get_zone(info["id"])
            changes = rrset_patch(rrsets, current_rrsets(zone, full.get("rrsets", [])))
            apex_ns = next(
                (r for r in full.get("rrsets", []) if r["type"] == "NS" and r["name"] == zone),
                None,
            )
            if sorted(r["content"] for r in (apex_ns or {}).get("records", [])) != sorted(ns):
                changes.append(
                    {
                        "name": zone,
                        "type": "NS",
                        "ttl": 3600,
                        "changetype": "REPLACE",
                        "records": [{"content": n, "disabled": False} for n in ns],
                    }
                )
            if changes:
                await pdns.patch_zone(info["id"], changes)
                result.updated.append(zone)
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("zone sync failed: %s: %s", zone, exc)
            result.failed.append(zone)

    for zone, info in existing.items():
        if info.get("account") == MANAGED_ACCOUNT and zone not in desired:
            try:
                await pdns.delete_zone(info["id"])
                result.deleted.append(zone)
            except httpx.HTTPError as exc:
                logger.error("zone delete failed: %s: %s", zone, exc)
                result.failed.append(zone)
    return result


async def run(settings: Settings) -> None:
    if not settings.pdns_api_url or not settings.pdns_api_key:
        raise SystemExit("PDNS_API_URL and PDNS_API_KEY must be set.")
    engine = create_engine(settings)
    sessionmaker = create_sessionmaker(engine)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with httpx.AsyncClient(
        base_url=settings.pdns_api_url,
        headers={"X-API-Key": settings.pdns_api_key},
        timeout=10.0,
    ) as client:
        pdns = PowerDNS(client)
        logger.info("pdns sync started, interval %ss", settings.pdns_sync_interval_seconds)
        while not stop.is_set():
            try:
                result = await sync_once(sessionmaker, pdns, list(settings.default_nameservers))
                if result.changed:
                    logger.info("pdns sync applied: %s", result.summary())
            except Exception:  # keep the worker alive; the next pass retries
                logger.exception("pdns sync pass failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=settings.pdns_sync_interval_seconds)
    await engine.dispose()


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s",'
        '"message":"%(message)s"}',
    )
    # One GET per pass would otherwise flood the log; failures are logged by the worker.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
