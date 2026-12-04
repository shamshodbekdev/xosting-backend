"""domain-service background worker: ``python -m app.worker``.

* consumes billing events (Redis stream, consumer group ``domain-service``) and turns
  paid domain orders into registrar jobs (app.registrar.handle_event);
* advances registrar jobs every WORKER_JOBS_INTERVAL_SECONDS;
* refreshes the exchange rate and registrar prices every PRICE_SYNC_HOURS, or at once
  when staff presses "sync" (``PricingSettings.sync_requested``);
* copies expiry dates from the registrar every REGISTRAR_SYNC_HOURS.

Every step is idempotent, so running two workers is safe (a Redis lock keeps the
periodic jobs to one at a time).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
from datetime import timedelta
from types import SimpleNamespace

import redis.asyncio as aioredis
from xosting_shared.logger import configure_logging

from . import pricing, registrar
from .config import Settings, get_settings
from .db import aware, create_engine, create_sessionmaker, utcnow
from .registrar_api import RegistrarAPI

logger = logging.getLogger("domain-service.worker")

GROUP = "domain-service"
LOCK_KEY = "domain-service:worker-lock"
MAX_EVENT_ATTEMPTS = 5


def make_api(settings: Settings) -> RegistrarAPI:
    return RegistrarAPI(
        settings.registrar_api_url,
        settings.registrar_api_key,
        settings.registrar_api_secret,
        operation_header=settings.registrar_operation_header,
        timeout=settings.registrar_timeout_seconds,
    )


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class Worker:
    def __init__(self, state, api: RegistrarAPI, name: str | None = None) -> None:
        self.state = state
        self.api = api
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.attempts: dict[str, int] = {}
        self.last_registrar_sync = None

    async def ensure_group(self) -> None:
        try:
            await self.state.redis.xgroup_create(
                self.state.settings.events_stream, GROUP, id="$", mkstream=True
            )
        except Exception as exc:  # BUSYGROUP: already there
            if "BUSYGROUP" not in str(exc):
                raise

    # ------------------------------------------------------------------ events
    async def poll_events(self, block_ms: int | None = 2000) -> int:
        redis, stream = self.state.redis, self.state.settings.events_stream
        handled = 0
        await redis.xautoclaim(stream, GROUP, self.name, 300_000, "0-0", count=50)
        for start, block in (("0", None), (">", block_ms)):
            kwargs = {"count": 50}
            if block is not None:
                kwargs["block"] = block
            for _s, entries in (
                await redis.xreadgroup(GROUP, self.name, {stream: start}, **kwargs) or []
            ):
                for entry_id, fields in entries:
                    entry_id = _text(entry_id)
                    if fields:
                        event = {_text(k): _text(v) for k, v in fields.items()}
                        if not await self._handle(entry_id, event):
                            continue  # retried on the next poll
                    await redis.xack(stream, GROUP, entry_id)
                    handled += 1
        return handled

    async def _handle(self, entry_id: str, event: dict) -> bool:
        try:
            payload = json.loads(event.get("payload") or "{}")
        except ValueError:
            return True
        try:
            async with self.state.sessionmaker() as session:
                await registrar.handle_event(session, self.state, event, payload)
        except Exception:
            attempts = self.attempts.get(entry_id, 0) + 1
            self.attempts[entry_id] = attempts
            logger.exception("domain event failed", extra={"event_id": event.get("id")})
            if attempts < MAX_EVENT_ATTEMPTS:
                return False
        self.attempts.pop(entry_id, None)
        return True

    # -------------------------------------------------------------- periodic
    async def tick(self) -> None:
        """Jobs, then price and registrar syncs when they are due."""
        redis = self.state.redis
        if not await redis.set(LOCK_KEY, self.name, nx=True, ex=300):
            return
        try:
            settings = self.state.settings
            async with self.state.sessionmaker() as session:
                await registrar.run_jobs(session, self.state, self.api)
            async with self.state.sessionmaker() as session:
                row = await pricing.get_settings_row(session)
                await session.commit()
                stale = row.last_sync_at is None or utcnow() - aware(row.last_sync_at) > timedelta(
                    hours=settings.price_sync_hours
                )
                if row.sync_requested or stale:
                    await pricing.sync(session, redis, self.api, fallback=settings.tld_prices)
            now = utcnow()
            if self.last_registrar_sync is None or now - self.last_registrar_sync > timedelta(
                hours=settings.registrar_sync_hours
            ):
                self.last_registrar_sync = now
                async with self.state.sessionmaker() as session:
                    await registrar.sync_registrar(session, self.api)
        finally:
            await redis.delete(LOCK_KEY)

    async def republish(self) -> None:
        """Publish the price list once at start-up, so a deploy or migration that changed
        zones reaches billing-service without waiting for the next price sync."""
        try:
            async with self.state.sessionmaker() as session:
                await pricing.publish(session, self.state.redis, self.state.settings.tld_prices)
        except Exception:
            logger.exception("price list publish failed")

    async def run(self, stop: asyncio.Event) -> None:
        await self.ensure_group()
        await self.republish()
        logger.info("domain worker started", extra={"consumer": self.name})

        async def events() -> None:
            while not stop.is_set():
                try:
                    await self.poll_events()
                except Exception:
                    logger.exception("event loop error")
                    await asyncio.sleep(10)

        async def periodic() -> None:
            while not stop.is_set():
                try:
                    await self.tick()
                except Exception:
                    logger.exception("periodic loop error")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(), self.state.settings.worker_jobs_interval_seconds
                    )

        tasks = [asyncio.create_task(events()), asyncio.create_task(periodic())]
        await stop.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main() -> None:
    settings = get_settings()
    configure_logging(f"{settings.service_name}-worker", settings.log_level)
    engine = create_engine(settings)
    state = SimpleNamespace(
        settings=settings,
        redis=aioredis.from_url(settings.redis_url),
        sessionmaker=create_sessionmaker(engine),
    )
    api = make_api(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await Worker(state, api).run(stop)
    finally:
        await api.aclose()
        await state.redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
