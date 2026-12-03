"""Redis state outside the FSM: the 10-minute token session, rate limits, caches.

The session token is kept encrypted (Redis writes an append-only file to disk) under its
own key with a fixed 10-minute TTL. FSM data never contains a token.
"""

from __future__ import annotations

import time

from redis.asyncio import Redis

from .crypto import TokenCipher

SESSION_TTL = 600
P = "wb:"


class Store:
    def __init__(self, redis: Redis, cipher: TokenCipher):
        self.r = redis
        self.cipher = cipher

    # ------------------------------------------------------------------ token session
    async def put_token(self, uid: int, token: str) -> None:
        await self.r.set(f"{P}tok:{uid}", self.cipher.encrypt(token), ex=SESSION_TTL)

    async def get_token(self, uid: int) -> str | None:
        blob = await self.r.get(f"{P}tok:{uid}")
        return self.cipher.decrypt(blob) if blob else None

    async def drop_token(self, uid: int) -> None:
        await self.r.delete(f"{P}tok:{uid}")

    # ------------------------------------------------------------------ rate limits
    async def hit(self, uid: int, per_min: int, burst: int = 15, burst_window: int = 5, kind: str = "m") -> bool:
        """True if the update may be handled: per-minute limit and a short burst window,
        counted separately for messages ("m") and button presses ("c")."""
        now = int(time.time())
        k1, k2 = f"{P}rl:{kind}:{uid}:{now // 60}", f"{P}rb:{kind}:{uid}:{now // burst_window}"
        pipe = self.r.pipeline()
        pipe.incr(k1)
        pipe.expire(k1, 70)
        pipe.incr(k2)
        pipe.expire(k2, burst_window + 2)
        n1, _, n2, _ = await pipe.execute()
        return n1 <= per_min and n2 <= burst

    async def first_warning(self, uid: int) -> bool:
        """True once per minute, so a flooding user gets one 'slow down' and then silence."""
        return bool(await self.r.set(f"{P}rw:{uid}", 1, ex=60, nx=True))

    # ------------------------------------------------------------------ subscription cache
    async def is_sub_cached(self, uid: int) -> bool:
        return bool(await self.r.get(f"{P}sub:{uid}"))

    async def cache_sub(self, uid: int) -> None:
        await self.r.set(f"{P}sub:{uid}", 1, ex=300)

    async def clear_sub_cache(self) -> None:
        async for k in self.r.scan_iter(f"{P}sub:*"):
            await self.r.delete(k)

    # ------------------------------------------------------------------ broadcast
    async def bc_lock(self, bid: int) -> bool:
        return bool(await self.r.set(f"{P}bc:running", bid, ex=6 * 3600, nx=True))

    async def bc_unlock(self) -> None:
        await self.r.delete(f"{P}bc:running")

    async def bc_running(self) -> int | None:
        v = await self.r.get(f"{P}bc:running")
        return int(v) if v else None

    async def bc_cancel(self, bid: int) -> None:
        await self.r.set(f"{P}bc:cancel:{bid}", 1, ex=6 * 3600)

    async def bc_cancelled(self, bid: int) -> bool:
        return bool(await self.r.get(f"{P}bc:cancel:{bid}"))
