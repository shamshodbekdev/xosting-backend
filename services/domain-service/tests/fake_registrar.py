"""An in-memory registrar speaking the upstream API (only what domain-service uses)."""

from __future__ import annotations

import json
import uuid

import httpx

PRICES = {
    # tld: (register, renew, transfer) USD for one year
    "com": ("10.00", "11.00", "10.50"),
    "net": ("12.00", "13.00", "12.50"),
    "org": ("9.00", "9.50", "9.00"),
    "io": ("35.00", "40.00", "39.00"),
    "ai": (None, "80.00", "80.00"),  # two-year minimum: no one-year registration
    "xyz": ("1.50", "13.00", "13.00"),
    "zzz": ("5.00", "5.00", None),
}


def _period(amount):
    return [
        {
            "period": {"value": 1, "unit": "y"},
            "priceInDefaultCurrency": {
                "finalPrice": {"amount": amount, "currency": "USD"},
                "regularPrice": {"amount": amount, "currency": "USD"},
            },
        }
    ]


class FakeRegistrar:
    def __init__(self, taken: set[str], premium: set[str]) -> None:
        self.taken = set(taken)
        self.premium = set(premium)
        self.domains: dict[str, dict] = {}
        self.contacts: dict[str, dict] = {}
        self.operations: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next: dict[str, int] = {}  # path prefix -> HTTP status
        self.operation_result = "success"

    def _op(self, kind: str, domain: str, **extra) -> httpx.Response:
        op_id = uuid.uuid4().hex
        self.operations[op_id] = {"status": "pending", "type": kind, "domain": domain, **extra}
        return httpx.Response(202, headers={"x-operation-id": op_id})

    def complete(self) -> None:
        """The registry finished every pending operation."""
        for op in self.operations.values():
            if op["status"] != "pending":
                continue
            op["status"] = self.operation_result
            if self.operation_result != "success":
                continue
            name = op["domain"]
            if op["type"] in ("register", "transfer"):
                self.taken.add(name)
                self.domains[name] = {
                    "name": name,
                    "registrationDate": "2026-12-04T10:00:00Z",
                    "expirationDate": f"{2026 + op.get('years', 1)}-12-04T10:00:00Z",
                    "nameservers": {"provider": "basic", "hosts": ["a.example", "b.example"]},
                }
            elif op["type"] == "renew":
                d = self.domains[name]
                year = int(d["expirationDate"][:4]) + op["years"]
                d["expirationDate"] = f"{year}{d['expirationDate'][4:]}"

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        self.calls.append((request.method, path))
        if request.headers.get("x-api-key") != "key":
            return httpx.Response(401, json={"detail": "bad key"})
        for prefix, code in list(self.fail_next.items()):
            if path.startswith(prefix):
                del self.fail_next[prefix]
                return httpx.Response(code, json={"detail": f"forced {code}"})
        body = json.loads(request.content) if request.content else {}

        if path == "/tlds/pricing":
            skip = int(request.url.params.get("skip", 0))
            take = int(request.url.params.get("take", 25))
            items = [
                {
                    "tld": tld,
                    "prices": {
                        op: _period(price)
                        for op, price in zip(("register", "renew", "transfer"), prices, strict=True)
                        if price
                    },
                }
                for tld, prices in PRICES.items()
            ]
            return httpx.Response(
                200, json={"items": items[skip : skip + take], "total": len(items)}
            )
        if path == "/domains/available":
            out = []
            for name in body["domains"]:
                tld = name.rsplit(".", 1)[-1]
                if tld not in PRICES:
                    out.append({"domain": name, "result": "tldNotSupported", "premiumPricing": []})
                elif name in self.premium:
                    out.append(
                        {
                            "domain": name,
                            "result": "available",
                            "premiumPricing": [
                                {"operation": "register", "price": 999, "currency": "USD"}
                            ],
                        }
                    )
                else:
                    result = "taken" if name in self.taken else "available"
                    out.append({"domain": name, "result": result, "premiumPricing": []})
            return httpx.Response(200, json={"domains": out})
        if path == "/contacts" and request.method == "PUT":
            for field in ("firstName", "lastName", "email", "address1", "city", "country", "phone"):
                if not body.get(field):
                    return httpx.Response(422, json={"detail": f"{field} is required"})
            contact_id = uuid.uuid4().hex[:28]
            self.contacts[contact_id] = body
            return httpx.Response(200, json={"contactId": contact_id})
        if path.startswith("/async-operations/"):
            op = self.operations.get(path.rsplit("/", 1)[1])
            if op is None:
                return httpx.Response(404, json={"detail": "no such operation"})
            return httpx.Response(
                200,
                json={"status": op["status"], "type": op["type"], "details": {}, "createdAt": "x"},
            )
        if path.startswith("/domains/"):
            parts = path.split("/")[2:]
            name = parts[0]
            rest = "/".join(parts[1:])
            if request.method == "POST" and rest == "":
                if name in self.taken:
                    return httpx.Response(422, json={"detail": "domain is not available"})
                assert body["autoRenew"] is False
                assert body["contacts"]["registrant"] in self.contacts
                return self._op("register", name, years=body["years"])
            if request.method == "POST" and rest == "transfer":
                assert body["authCode"]
                return self._op("transfer", name, years=1)
            if request.method == "POST" and rest == "renew":
                current = self.domains[name]["expirationDate"]
                if body["currentExpirationDate"] != current:
                    return httpx.Response(422, json={"detail": "wrong expiration date"})
                return self._op("renew", name, years=body["years"])
            if request.method == "GET" and rest == "":
                if name not in self.domains:
                    return httpx.Response(404, json={"detail": "not found"})
                return httpx.Response(200, json=self.domains[name])
            if request.method == "PUT" and rest == "nameservers":
                self.domains[name]["nameservers"] = {
                    "provider": body["provider"],
                    "hosts": body["hosts"],
                }
                return httpx.Response(200, json=body)
            if request.method == "PUT" and rest == "transfer/lock":
                return httpx.Response(200, json=body)
            if request.method == "GET" and rest == "transfer/auth-code":
                return httpx.Response(200, json={"authCode": "Xy7#code", "expires": "x"})
        if path == "/domains" and request.method == "GET":
            items = list(self.domains.values())
            return httpx.Response(200, json={"items": items, "total": len(items)})
        return httpx.Response(404, json={"detail": f"unhandled {request.method} {path}"})
