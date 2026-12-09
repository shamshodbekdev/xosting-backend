"""Bot API calls made on behalf of a user's bot (getMe, setWebhook, ...).

Never raises with the token in the message: network problems become NetworkError("network"),
and the URL (which contains the token) is never logged or put into an exception.
"""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot"
# The path to api.telegram.org sometimes resets new connections. A request that never
# connected was never received, so it is safe to send again.
CONNECT_RETRIES = (0.3, 1.0, 2.5)


class NetworkError(Exception):
    pass


class TelegramClient:
    def __init__(self, base: str = API, timeout: float = 20.0):
        self._base = base
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def call(self, token: str, method: str, params: dict | None = None) -> dict:
        """Returns Telegram's JSON ({"ok": ..}) for any HTTP status; NetworkError otherwise."""
        data = {}
        for k, v in (params or {}).items():
            if v is None:
                continue
            data[k] = json.dumps(v) if isinstance(v, list | dict) else ("true" if v is True else str(v))
        for delay in (*CONNECT_RETRIES, None):
            try:
                return await self._post(token, method, data)
            except aiohttp.ClientConnectorError as e:
                if delay is None:
                    log.warning("Bot API %s failed: %s", method, type(e).__name__)
                    raise NetworkError("network") from None
                log.info("Bot API %s: connection failed, retrying in %ss", method, delay)
                await asyncio.sleep(delay)
            except (aiohttp.ClientError, TimeoutError) as e:
                log.warning("Bot API %s failed: %s", method, type(e).__name__)
                raise NetworkError("network") from None
        raise NetworkError("network")  # unreachable

    async def _post(self, token: str, method: str, data: dict) -> dict:
        sess = await self._sess()
        async with sess.post(f"{self._base}{token}/{method}", data=data, allow_redirects=False) as r:
            text = await r.text()
            try:
                body = json.loads(text)
            except ValueError:
                body = {"ok": False, "error_code": r.status, "description": f"HTTP {r.status}"}
            if not isinstance(body, dict):
                body = {"ok": False, "error_code": r.status, "description": f"HTTP {r.status}"}
            return body
