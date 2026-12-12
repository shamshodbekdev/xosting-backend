from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", frozen=True, env_ignore_empty=True)

    service_name: str = "hosting-service"
    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = Field(..., description="postgresql+asyncpg://user:pass@host/db")
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_auto_create: bool = Field(False, description="Create tables on startup (tests/dev only).")

    redis_url: str = "redis://localhost:6379/0"
    # service-to-service calls (billing-service -> /internal/v1/hosting/...)
    internal_api_token: str = ""
    events_stream: str = "xosting.events"
    billing_consumer_enabled: bool = Field(
        True, description="Create/suspend/resume/terminate accounts from billing events."
    )

    jwt_secret: str
    jwt_issuer: str = "xosting-auth"
    jwt_audience: str = "xosting-api"

    ispmanager_url: str = Field(..., description="e.g. https://panel.xosting.net:1500")
    ispmanager_username: str
    ispmanager_password: SecretStr
    ispmanager_verify_tls: bool = True
    ispmanager_timeout_seconds: float = 20.0
    hosting_server_name: str = "web-01.xosting.net"
    # every account gets <label>.<zone> (app/subdomains.py); DNS: *.<zone> A -> this server
    free_subdomain_zone: str = "xosting.net"
    # public IPv4 of the hosting server: a site name gets a Let's Encrypt certificate once
    # its DNS points here. Empty = no automatic certificates.
    hosting_server_ip: str = ""
    certificates_check_seconds: int = 300
    # PHP of a new account's site (ISPmanager would pick the newest); the customer can
    # change it. Empty = ISPmanager's choice.
    default_php_version: str = "7.4"
    # the panel as customers' browsers reach it (one-click login); empty = ispmanager_url
    panel_public_url: str = ""

    # plan code (billing-service) -> ISPmanager preset (template)
    hosting_plan_presets: dict[str, str] = {
        "hosting-nano": "nano",
        "hosting-mini": "mini",
        "hosting-start": "start",
        "hosting-plus": "plus",
        "hosting-standard": "standard",
        "hosting-smart": "smart",
        "hosting-expert": "expert",
        "hosting-max": "max",
        "hosting-mega": "mega",
        "hosting-ultra": "ultra",
        # retired 2026-12-12: no longer sold, kept for the accounts still on them
        "hosting-business": "business",
        "hosting-premium": "premium",
        "hosting-ultimate": "ultimate",
    }


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
