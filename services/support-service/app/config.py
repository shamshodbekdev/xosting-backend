from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", frozen=True, env_ignore_empty=True)

    service_name: str = "support-service"
    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = Field(..., description="postgresql+asyncpg://user:pass@host/db")
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_auto_create: bool = False

    redis_url: str = "redis://localhost:6379/0"
    events_stream: str = "xosting.events"
    pubsub_channel_prefix: str = "support:ticket:"

    jwt_secret: str
    jwt_issuer: str = "xosting-auth"
    jwt_audience: str = "xosting-api"

    # Shared secret for service-to-service calls (``/internal/v1/*``); empty disables them.
    internal_api_token: str = ""

    ws_heartbeat_seconds: float = 25.0
    max_message_length: int = 10_000

    # Website chat
    # an operator is online while heartbeats keep coming (background tabs may send one a minute)
    chat_presence_ttl_seconds: int = 120
    chat_sessions_per_ip_per_hour: int = 6
    chat_messages_per_session_per_10min: int = 30
    chat_max_message_length: int = 2000


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
