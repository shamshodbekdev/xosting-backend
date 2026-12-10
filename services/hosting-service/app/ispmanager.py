"""Async client for the ISPmanager 6 API.

ISPmanager exposes every panel action as ``func=<name>`` on ``/ispmgr``.
Credentials are sent in the POST body (never the query string) so they do not
end up in proxy/access logs. Responses use ``out=json``; errors arrive as
HTTP 200 with a ``doc.error`` object, which we translate into exceptions.

Reference: https://docs.ispmanager.com/ispmanager6/api
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)


# usage key -> list function counted for the account (see ISPManagerClient.usage)
USAGE_LISTS = {
    "sites": "webdomain",
    "domains": "domain",
    "mail_domains": "emaildomain",
    "mailboxes": "email",
    "databases": "db",
    "ftp_users": "ftp.user",
}


class ISPManagerError(Exception):
    def __init__(self, message: str, *, code: str | None = None, obj: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.obj = obj

    @property
    def already_exists(self) -> bool:
        return self.code == "exists"


class ISPManagerUnavailable(ISPManagerError):
    """Transport-level failure (timeouts, 5xx); safe to retry."""


def _error_message(error: dict[str, Any]) -> str:
    """Text of a ``doc.error``. ``msg`` is usually ``{"$": text}``, but ISPmanager sends a
    list of them when a plugin handler supplies its own message."""
    msg = error.get("msg")
    if isinstance(msg, list):
        msg = msg[0] if msg else None
    text = msg.get("$") if isinstance(msg, dict) else msg
    return str(text or error.get("$type") or "unknown error").strip()


def _value(field: Any) -> str:
    """``{"$": "x"}`` -> "x" (ISPmanager wraps every JSON value)."""
    if isinstance(field, dict):
        field = field.get("$")
    return "" if field is None else str(field)


class ISPManagerClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        timeout: float = 20.0,
        verify_tls: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._auth = f"{username}:{password}"
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=5.0),
            verify=verify_tls,
            transport=transport,
            headers={"User-Agent": "xosting-hosting-service/1.0"},
        )

    @property
    def panel_url(self) -> str:
        return f"{self._http.base_url}/ispmgr"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, func: str, **params: Any) -> dict[str, Any]:
        data = {"authinfo": self._auth, "out": "json", "func": func, **params}
        try:
            response = await self._http.post("/ispmgr", data=data)
        except httpx.HTTPError as exc:
            raise ISPManagerUnavailable(f"ISPmanager request failed: {exc}") from exc
        if response.status_code >= 500:
            raise ISPManagerUnavailable(f"ISPmanager returned HTTP {response.status_code}")
        if response.status_code >= 400:
            raise ISPManagerError(f"ISPmanager returned HTTP {response.status_code}")

        try:
            doc = response.json().get("doc", {})
        except ValueError as exc:
            raise ISPManagerError("ISPmanager returned a non-JSON response") from exc

        error = doc.get("error")
        if error:
            message = _error_message(error)
            logger.warning(
                "ispmanager error",
                extra={"func": func, "code": error.get("$type"), "detail": message},
            )
            raise ISPManagerError(message, code=error.get("$type"), obj=error.get("$object"))
        return doc

    # ---- users ---------------------------------------------------------------
    async def create_user(self, username: str, password: str, preset: str) -> None:
        await self.call(
            "user.edit", sok="ok", name=username, passwd=password, confirm=password, preset=preset
        )

    async def set_password(self, username: str, password: str) -> None:
        await self.call("user.edit", sok="ok", elid=username, passwd=password, confirm=password)

    async def suspend_user(self, username: str) -> None:
        await self.call("user.suspend", elid=username)

    async def resume_user(self, username: str) -> None:
        await self.call("user.resume", elid=username)

    async def delete_user(self, username: str) -> None:
        await self.call("user.delete", elid=username)

    async def release_mysql(self, username: str) -> dict[str, Any]:
        """Kill the account's MySQL connections and lift its MySQL Governor restriction.

        ``xosting.release_mysql`` is a function of the xosting.net ISPmanager plugin
        (deploy/ispmanager/plugin). ISPmanager's ``user.delete`` blocks while Governor
        holds the account's queries in the account's LVE, so call this first.
        """
        doc = await self.call("xosting.release_mysql", elid=username)
        return {
            key: (doc.get(key) or {}).get("$") if isinstance(doc.get(key), dict) else doc.get(key)
            for key in ("mysql_users", "restricted", "killed")
        }

    async def apply_limits(self, username: str) -> str | None:
        """Apply the plan's inode limit (plugin function ``xosting.apply_limits``).

        ISPmanager presets enforce disk space but cannot express a file-count limit, so
        the xosting.net plugin sets it from deploy/ispmanager/plans.tsv. Returns the
        account's inode limit as the panel reports it ("0" = unlimited).
        """
        doc = await self.call("xosting.apply_limits", elid=username)
        inodes = doc.get("inodes")
        return inodes.get("$") if isinstance(inodes, dict) else inodes

    async def clear_limits(self, username: str) -> None:
        """Remove the account's inode limit before ``user.delete``.

        ISPmanager deletes the user but leaves the user quota on the UID, and the next
        account given that UID would inherit it.
        """
        await self.call("xosting.apply_limits", elid=username, clear="yes")

    async def preset_limits(self, preset: str) -> dict[str, str]:
        """The ``limit_*`` values of an ISPmanager preset ("" = unlimited)."""
        doc = await self.call("preset.edit", elid=preset)
        if not doc.get("name"):
            raise ISPManagerError(f"preset {preset} does not exist")
        return {
            key: _value(value) or ""
            for key, value in doc.items()
            if key.startswith("limit_") and not key.endswith(("_enabled", "_inaccess"))
        }

    async def change_preset(self, username: str, preset: str) -> None:
        """Move an existing account to another preset with all of the preset's limits.

        ISPmanager copies a preset's limits only when a user is created, so the limits
        (disk quota, sites, mail, databases, CloudLinux LVE) are passed explicitly.
        """
        limits = await self.preset_limits(preset)
        await self.call("user.edit", sok="ok", elid=username, preset=preset, **limits)

    async def usage(self, username: str) -> dict[str, int]:
        """What the account uses now: disk (MB) and the number of each resource."""
        user = next((u for u in await self.list_users() if u.get("name") == username), None)
        if user is None:
            raise ISPManagerError(f"user {username} does not exist")
        used = {"disk_mb": int(float(user.get("quota_used") or 0))}
        for key, func in USAGE_LISTS.items():
            doc = await self.call(func, su=username)
            elems = doc.get("elem") or []
            used[key] = len(elems) if isinstance(elems, list) else 1
        return used

    async def list_users(self) -> list[dict[str, Any]]:
        doc = await self.call("user")
        return [
            {
                key: (value.get("$") if isinstance(value, dict) else value)
                for key, value in elem.items()
            }
            for elem in doc.get("elem", [])
        ]

    # ---- web domains ---------------------------------------------------------
    async def create_web_domain(
        self,
        domain: str,
        owner: str,
        email: str,
        aliases: list[str] | None = None,
        php_version: str = "",
    ) -> None:
        """The account's site. ``aliases`` default to ``www.<domain>``; ``php_version``
        ("7.4") runs it on that PHP (LSAPI) instead of ISPmanager's newest."""
        names = [f"www.{domain}"] if aliases is None else aliases
        php = (
            {"php": "on", "php_mode": "php_mode_lsapi", "php_lsapi_version": php_version}
            if php_version
            else {}
        )
        # HTTPS from the start with a self-signed stand-in; certificates.py replaces it
        # with Let's Encrypt as soon as the names point at this server
        await self.call(
            "webdomain.edit",
            sok="ok",
            name=domain,
            aliases=" ".join(names),
            owner=owner,
            email=email,
            secure="on",
            ssl_cert="selfsigned",
            # speed: gzip for text, a week of browser cache for static files
            srv_gzip="on",
            gzip_level="5",
            srv_cache="on",
            expire_times="expire_times_d",
            expire_period="7",
            **php,
        )

    async def redirect_to_https(self, owner: str, domain: str) -> None:
        await self.call("webdomain.edit", su=owner, elid=domain, sok="ok", redirect_http="on")

    # ---- certificates --------------------------------------------------------
    async def issue_certificate(self, owner: str, site: str, names: list[str], email: str) -> str:
        """Order a Let's Encrypt certificate for ``names`` of ``owner``'s site ``site``
        and put it on the site once issued. ISPmanager validates and issues it in the
        background (see certificate_state). Returns the certificate's name."""
        form = await self.call("letsencrypt.generate", su=owner, domain_name=site)
        name = _value(form.get("crtname")) or f"{site}_le"
        await self.call(
            "letsencrypt.generate",
            su=owner,
            sok="ok",
            domain_name=site,
            domain=" ".join(names),
            crtname=name,
            domain_type="web",
            enable_cert="on",
            email=email,
            keylen="2048",
        )
        return name

    async def issued_certificate(self, owner: str, names: list[str]) -> str | None:
        """An issued (not self-signed) certificate of ``owner`` that covers every one of
        ``names`` and is valid for at least two more weeks, or None. Reusing one keeps
        Let's Encrypt from being asked again for names it already certified: it allows
        five certificates for the same names a week."""
        soon = (datetime.now(UTC) + timedelta(days=14)).date().isoformat()
        doc = await self.call("sslcert", su=owner)
        best: tuple[str, str] | None = None
        for elem in doc.get("elem", []):
            kind = elem.get("type")
            kind = kind.get("$orig") if isinstance(kind, dict) else kind
            if (kind or _value(elem.get("cert_type"))) != "ssl_existing":
                continue
            until = _value(elem.get("valid_after"))  # ISPmanager's name for the end date
            if until < soon or not set(names) <= set(_value(elem.get("info")).split()):
                continue
            if best is None or until > best[1]:
                best = (_value(elem.get("key")), until)
        return best[0] if best else None

    async def use_certificate(self, owner: str, site: str, name: str) -> None:
        await self.call("webdomain.edit", su=owner, elid=site, sok="ok", ssl_cert=name)

    async def certificate_state(self, owner: str, name: str) -> str:
        """ "processing", "issued" or "failed" (also when the certificate is gone)."""
        doc = await self.call("sslcert", su=owner)
        for elem in doc.get("elem", []):
            if _value(elem.get("key")) != name:
                continue
            if "on" in (
                _value(elem.get("letsencrypt_processing")),
                _value(elem.get("letsencrypt_verifying")),
            ):
                return "processing"
            kind = elem.get("type")
            kind = kind.get("$orig") if isinstance(kind, dict) else kind
            return (
                "issued" if (kind or _value(elem.get("cert_type"))) == "ssl_existing" else "failed"
            )
        return "failed"

    # ---- sessions ------------------------------------------------------------
    async def new_session_key(self, username: str, key: str) -> None:
        """Register a one-time login key for ``username``.

        The browser then opens ``/ispmgr?func=auth&username=<u>&key=<key>`` and lands in
        the panel signed in as that user; ISPmanager accepts the key once.
        """
        await self.call("session.newkey", username=username, key=key)
