import json
import uuid
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import DnsRecord, Domain, DomainStatus, RecordType
from app.pdns_sync import (
    MANAGED_ACCOUNT,
    PowerDNS,
    desired_rrsets,
    quote_txt,
    rrset_patch,
    sync_once,
)

NS = ["ns1.xosting.net", "ns2.xosting.net"]


class FakePowerDNS:
    """Just enough of the PowerDNS v1 zones API to exercise the worker."""

    def __init__(self) -> None:
        self.zones: dict[str, dict] = {}
        self.writes = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "k"
        path = unquote(request.url.path).removeprefix("/api/v1/servers/localhost")
        if path == "/zones" and request.method == "GET":
            return httpx.Response(
                200, json=[{"id": z, "name": z, **v["meta"]} for z, v in self.zones.items()]
            )
        if path == "/zones" and request.method == "POST":
            body = json.loads(request.content)
            name = body["name"]
            rrsets = {
                (name, "SOA"): {
                    "name": name,
                    "type": "SOA",
                    "ttl": 3600,
                    "records": [{"content": "soa 1"}],
                },
                (name, "NS"): {
                    "name": name,
                    "type": "NS",
                    "ttl": 3600,
                    "records": [{"content": n} for n in body["nameservers"]],
                },
            }
            for r in body["rrsets"]:
                rrsets[(r["name"], r["type"])] = r
            self.zones[name] = {"meta": {"account": body["account"]}, "rrsets": rrsets}
            self.writes += 1
            return httpx.Response(201, json={})
        zone = path.removeprefix("/zones/")
        if zone not in self.zones:
            return httpx.Response(404, json={"error": "not found"})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": zone,
                    "name": zone,
                    "rrsets": list(self.zones[zone]["rrsets"].values()),
                },
            )
        if request.method == "PATCH":
            for r in json.loads(request.content)["rrsets"]:
                key = (r["name"], r["type"])
                if r["changetype"] == "DELETE":
                    self.zones[zone]["rrsets"].pop(key, None)
                else:
                    self.zones[zone]["rrsets"][key] = r
            self.writes += 1
            return httpx.Response(204)
        if request.method == "DELETE":
            del self.zones[zone]
            self.writes += 1
            return httpx.Response(204)
        return httpx.Response(405)

    def contents(self, zone: str, name: str, rtype: str) -> list[str]:
        rrset = self.zones[zone]["rrsets"].get((name, rtype))
        return sorted(r["content"] for r in rrset["records"]) if rrset else []


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def pdns():
    fake = FakePowerDNS()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fake.handler),
        base_url="http://pdns",
        headers={"X-API-Key": "k"},
    ) as client:
        yield fake, PowerDNS(client)


def rec(
    rtype: str, name: str, content: str, ttl: int = 3600, priority: int | None = None
) -> DnsRecord:
    return DnsRecord(type=RecordType(rtype), name=name, content=content, ttl=ttl, priority=priority)


async def add_domain(
    db, name: str, records: list[DnsRecord], status=DomainStatus.ACTIVE
) -> uuid.UUID:
    async with db() as session:
        domain = Domain(user_id=uuid.uuid4(), name=name, tld=name.rsplit(".", 1)[1], status=status)
        domain.records = records
        session.add(domain)
        await session.commit()
        return domain.id


def test_rrsets_render_presentation_format():
    domain = Domain(name="example.uz")
    domain.records = [
        rec("A", "@", "1.2.3.4", ttl=600),
        rec("A", "@", "5.6.7.8", ttl=300),
        rec("CNAME", "www", "example.uz"),
        rec("MX", "@", "mail.example.uz", priority=10),
        rec("SRV", "_sip._tcp", "5 5060 sip.example.uz", priority=1),
        rec("TXT", "@", 'v=spf1 include:"x" -all'),
        rec("CAA", "@", '0 issue "letsencrypt.org"'),
        rec("NS", "@", "ns.elsewhere.com"),  # apex NS is managed, ignored
        rec("NS", "sub", "ns.elsewhere.com"),  # delegation is kept
    ]
    rrsets = desired_rrsets(domain)
    assert rrsets[("example.uz.", "A")] == (300, ("1.2.3.4", "5.6.7.8"))
    assert rrsets[("www.example.uz.", "CNAME")] == (3600, ("example.uz.",))
    assert rrsets[("example.uz.", "MX")] == (3600, ("10 mail.example.uz.",))
    assert rrsets[("_sip._tcp.example.uz.", "SRV")] == (3600, ("1 5 5060 sip.example.uz.",))
    assert rrsets[("example.uz.", "TXT")] == (3600, ('"v=spf1 include:\\"x\\" -all"',))
    assert rrsets[("example.uz.", "CAA")] == (3600, ('0 issue "letsencrypt.org"',))
    assert ("example.uz.", "NS") not in rrsets
    assert rrsets[("sub.example.uz.", "NS")] == (3600, ("ns.elsewhere.com.",))


def test_long_txt_is_split_into_strings():
    assert quote_txt("a" * 300) == f'"{"a" * 255}" "{"a" * 45}"'
    assert quote_txt('"already quoted"') == '"already quoted"'


def test_patch_is_empty_when_in_sync():
    state = {("a.uz.", "A"): (60, ("1.1.1.1",))}
    assert rrset_patch(state, dict(state)) == []
    assert rrset_patch({}, state) == [{"name": "a.uz.", "type": "A", "changetype": "DELETE"}]


async def test_sync_creates_updates_and_deletes_zones(db, pdns):
    fake, client = pdns
    domain_id = await add_domain(
        db, "shop.uz", [rec("A", "@", "10.0.0.1"), rec("A", "www", "10.0.0.1")]
    )
    await add_domain(db, "pending.uz", [], status=DomainStatus.PENDING_REGISTRATION)
    await add_domain(db, "gone.uz", [rec("A", "@", "10.0.0.9")], status=DomainStatus.CANCELLED)

    result = await sync_once(db, client, NS)
    assert sorted(result.created) == ["pending.uz.", "shop.uz."]
    assert fake.contents("shop.uz.", "www.shop.uz.", "A") == ["10.0.0.1"]
    assert fake.contents("shop.uz.", "shop.uz.", "NS") == ["ns1.xosting.net.", "ns2.xosting.net."]
    assert "gone.uz." not in fake.zones

    # Idempotent: nothing changed, nothing written.
    writes = fake.writes
    result = await sync_once(db, client, NS)
    assert not result.changed and fake.writes == writes

    # Edit a record and drop another: only the difference is patched.
    async with db() as session:
        domain = await session.get(Domain, domain_id)
        await session.refresh(domain, ["records"])
        for r in list(domain.records):
            if r.name == "www":
                domain.records.remove(r)
            else:
                r.content = "10.0.0.2"
        await session.commit()
    result = await sync_once(db, client, NS)
    assert result.updated == ["shop.uz."]
    assert fake.contents("shop.uz.", "shop.uz.", "A") == ["10.0.0.2"]
    assert fake.contents("shop.uz.", "www.shop.uz.", "A") == []

    # Suspended domain: its managed zone is removed.
    async with db() as session:
        domain = await session.get(Domain, domain_id)
        domain.status = DomainStatus.SUSPENDED
        await session.commit()
    result = await sync_once(db, client, NS)
    assert result.deleted == ["shop.uz."]
    assert "shop.uz." not in fake.zones


async def test_sync_never_touches_foreign_zones(db, pdns):
    fake, client = pdns
    fake.zones["xosting.net."] = {"meta": {"account": ""}, "rrsets": {}}
    fake.zones["other.uz."] = {"meta": {"account": "someone-else"}, "rrsets": {}}
    await add_domain(db, "xosting.net", [rec("A", "@", "1.1.1.1")])

    result = await sync_once(db, client, NS)
    assert result.skipped == ["xosting.net."]
    assert fake.zones["xosting.net."]["rrsets"] == {}
    assert "other.uz." in fake.zones
    assert fake.writes == 0
    assert MANAGED_ACCOUNT != ""


async def test_result_summary_is_loggable(db, pdns, caplog):
    """Regression: log calls must not use reserved LogRecord keys such as ``created``."""
    import logging

    from app.pdns_sync import logger

    fake, client = pdns
    await add_domain(db, "log.uz", [rec("A", "@", "10.0.0.1")])
    result = await sync_once(db, client, NS)
    with caplog.at_level(logging.INFO, logger=logger.name):
        logger.info("pdns sync applied: %s", result.summary())
    assert "created=log.uz." in caplog.text
