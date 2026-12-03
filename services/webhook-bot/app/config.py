"""Settings from the environment (docker-compose.webhook-bot.yml fills them from .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _ids(value: str) -> list[int]:
    return [int(x) for x in value.replace(",", " ").split() if x.strip().lstrip("-").isdigit()]


@dataclass(frozen=True)
class Config:
    token: str
    owner_id: int
    seed_admin_ids: list[int]
    database_url: str
    redis_url: str
    # Fernet key(s), comma separated: the first encrypts, all decrypt (key rotation).
    enc_keys: list[str]
    webhook_url: str
    webhook_secret: str
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    webhook_path: str = "/tg/webhook"
    site_url: str = "https://bot.xosting.net"
    hosting_url: str = "https://xosting.net"
    log_level: str = "INFO"
    set_webhook_on_start: bool = True
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ
        return cls(
            token=env["WEBHOOK_BOT_TOKEN"].strip(),
            owner_id=int(env["WEBHOOK_BOT_OWNER_ID"]),
            seed_admin_ids=_ids(env.get("WEBHOOK_BOT_ADMIN_IDS", "")),
            database_url=env["WEBHOOK_BOT_DATABASE_URL"],
            redis_url=env.get("WEBHOOK_BOT_REDIS_URL", "redis://redis:6379/4"),
            enc_keys=[k.strip() for k in env["WEBHOOK_BOT_ENC_KEY"].split(",") if k.strip()],
            webhook_url=env.get("WEBHOOK_BOT_PUBLIC_URL", "https://bot.xosting.net/tg/webhook"),
            webhook_secret=env["WEBHOOK_BOT_SECRET"].strip(),
            listen_port=int(env.get("WEBHOOK_BOT_LISTEN_PORT", "8080")),
            log_level=env.get("LOG_LEVEL", "INFO"),
            set_webhook_on_start=env.get("WEBHOOK_BOT_SET_WEBHOOK", "1") == "1",
        )
