"""HTTP client for the upstream domain registrar.

The registrar's address, credentials and the response header that carries the id of
an asynchronous operation come from the environment (REGISTRAR_API_URL,
REGISTRAR_API_KEY, REGISTRAR_API_SECRET, REGISTRAR_OPERATION_HEADER) and are never
shown to customers. Every customer-facing text says "xosting.net".

Long-running calls (register, renew, transfer) answer 202 with an operation id that is
polled with :meth:`RegistrarAPI.operation`.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class RegistrarError(Exception):
    """A call failed. ``retryable`` is False when sending it again cannot help."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class NotConfigured(RegistrarError):
    def __init__(self) -> None:
        super().__init__("registrar API is not configured", retryable=False)


@dataclass(frozen=True)
class TldCost:
    tld: str
    register: Decimal | None  # one year, USD
    renew: Decimal | None
    transfer: Decimal | None


@dataclass(frozen=True)
class Operation:
    status: str  # pending | success | failed
    details: dict


def _one_year(entries: list[dict] | None) -> Decimal | None:
    """The price of a one-year period, or None when the zone has no such period."""
    for entry in entries or []:
        period = entry.get("period") or {}
        if period.get("value") == 1 and period.get("unit") == "y":
            price = (entry.get("priceInDefaultCurrency") or {}).get("finalPrice") or {}
            if price.get("currency", "USD") != "USD" or price.get("amount") is None:
                return None
            return Decimal(str(price["amount"]))
    return None


def parse_tld_prices(item: dict) -> TldCost:
    prices = item.get("prices") or {}
    return TldCost(
        tld=str(item["tld"]).lower(),
        register=_one_year(prices.get("register")),
        renew=_one_year(prices.get("renew")),
        transfer=_one_year(prices.get("transfer")),
    )


class RegistrarAPI:
    def __init__(
        self,
        base_url: str,
        key: str,
        secret: str,
        *,
        operation_header: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        page_delay: float = 0.4,
    ) -> None:
        self.configured = bool(base_url and key and secret and operation_header)
        self.operation_header = operation_header.lower()
        self.page_delay = page_delay
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") if base_url else "http://registrar.invalid",
            timeout=timeout,
            transport=transport,
            headers={
                "X-API-Key": key,
                "X-API-Secret": secret,
                "Accept": "application/json",
                "User-Agent": "xosting-domain-service/1.0",
            },
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ transport
    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self.configured:
            raise NotConfigured()
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise RegistrarError(f"{method} {path}: {type(exc).__name__}") from exc
        if response.status_code < 400:
            return response
        try:
            detail = response.json().get("detail") or response.text
        except ValueError:
            detail = response.text
        detail = str(detail)[:500]
        retryable = response.status_code in (408, 409, 425, 429) or response.status_code >= 500
        raise RegistrarError(
            f"{method} {path} -> {response.status_code}: {detail}",
            status=response.status_code,
            retryable=retryable,
        )

    def _operation_id(self, response: httpx.Response) -> str:
        value = response.headers.get(self.operation_header)
        if not value:
            raise RegistrarError("the registrar did not return an operation id", retryable=False)
        return value

    # --------------------------------------------------------------------- prices
    async def tld_prices(self) -> list[TldCost]:
        """Every zone the registrar sells, with its one-year prices (USD)."""
        out: list[TldCost] = []
        skip, total = 0, None
        while total is None or skip < total:
            data = (
                await self._call("GET", "/tlds/pricing", params={"take": 25, "skip": skip})
            ).json()
            items = data.get("items") or []
            total = int(data.get("total") or 0)
            out += [parse_tld_prices(item) for item in items]
            if not items:
                break
            skip += len(items)
            if skip < total:
                await asyncio.sleep(self.page_delay)  # the pricing endpoints are rate limited
        return out

    # --------------------------------------------------------------- availability
    async def available(self, domains: list[str]) -> dict[str, str]:
        """``{domain: available|taken|premium|unsupported|unknown}`` (at most 20 names)."""
        data = (await self._call("POST", "/domains/available", json={"domains": domains})).json()
        result: dict[str, str] = {}
        for item in data.get("domains") or []:
            status = item.get("result")
            if status == "available" and item.get("premiumPricing"):
                status = "premium"
            elif status == "tldNotSupported":
                status = "unsupported"
            elif status not in ("available", "taken"):
                status = "unknown"
            result[str(item.get("domain", "")).lower()] = status
        return result

    # ------------------------------------------------------------------- contacts
    async def save_contact(self, contact: dict) -> str:
        data = (await self._call("PUT", "/contacts", json=contact)).json()
        return str(data["contactId"])

    # -------------------------------------------------------------------- domains
    @staticmethod
    def _order(contact_id: str, privacy: bool) -> dict:
        return {
            "autoRenew": False,  # renewals are billed and sent by xosting.net
            "privacyProtection": {"level": "high" if privacy else "public", "userConsent": True},
            "contacts": {
                "registrant": contact_id,
                "admin": contact_id,
                "tech": contact_id,
                "billing": contact_id,
            },
        }

    async def register(self, domain: str, years: int, contact_id: str, privacy: bool = True) -> str:
        body = {**self._order(contact_id, privacy), "years": years}
        return self._operation_id(await self._call("POST", f"/domains/{domain}", json=body))

    async def transfer(
        self, domain: str, auth_code: str, contact_id: str, privacy: bool = True
    ) -> str:
        body = {**self._order(contact_id, privacy), "authCode": auth_code}
        return self._operation_id(
            await self._call("POST", f"/domains/{domain}/transfer", json=body)
        )

    async def renew(self, domain: str, years: int, current_expiration: str) -> str:
        body = {"years": years, "currentExpirationDate": current_expiration}
        return self._operation_id(await self._call("POST", f"/domains/{domain}/renew", json=body))

    async def operation(self, operation_id: str) -> Operation:
        data = (await self._call("GET", f"/async-operations/{operation_id}")).json()
        return Operation(status=str(data.get("status")), details=data.get("details") or {})

    async def info(self, domain: str) -> dict:
        return (await self._call("GET", f"/domains/{domain}")).json()

    async def set_nameservers(self, domain: str, hosts: list[str]) -> None:
        await self._call(
            "PUT", f"/domains/{domain}/nameservers", json={"provider": "custom", "hosts": hosts}
        )

    async def set_transfer_lock(self, domain: str, locked: bool) -> None:
        await self._call("PUT", f"/domains/{domain}/transfer/lock", json={"isLocked": locked})

    async def auth_code(self, domain: str) -> str:
        data = (await self._call("GET", f"/domains/{domain}/transfer/auth-code")).json()
        return str(data["authCode"])

    async def list_domains(self) -> list[dict]:
        out: list[dict] = []
        skip, total = 0, None
        while total is None or skip < total:
            data = (await self._call("GET", "/domains", params={"take": 100, "skip": skip})).json()
            items = data.get("items") or []
            total = int(data.get("total") or 0)
            out += items
            if not items:
                break
            skip += len(items)
        return out
