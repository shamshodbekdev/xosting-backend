from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", frozen=True, env_ignore_empty=True)

    service_name: str = "domain-service"
    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = Field(..., description="postgresql+asyncpg://user:pass@host/db")
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_auto_create: bool = False

    redis_url: str = "redis://localhost:6379/0"
    events_stream: str = "xosting.events"

    jwt_secret: str
    jwt_issuer: str = "xosting-auth"
    jwt_audience: str = "xosting-api"

    rdap_base_url: str = "https://rdap.org"
    rdap_timeout_seconds: float = 5.0
    availability_cache_seconds: int = 300

    default_nameservers: list[str] = ["ns1.xosting.net", "ns2.xosting.net"]

    # PowerDNS publishing (app.pdns_sync worker). Empty URL/key = worker refuses to start.
    pdns_api_url: str = ""
    pdns_api_key: str = ""
    pdns_sync_interval_seconds: float = 30.0
    # Upstream registrar (app.registrar_api). Empty = not connected: orders wait for staff.
    registrar_api_url: str = ""
    registrar_api_key: str = ""
    registrar_api_secret: str = ""
    registrar_operation_header: str = ""
    registrar_timeout_seconds: float = 20.0
    # app.worker
    worker_jobs_interval_seconds: float = 10.0
    price_sync_hours: float = 12.0
    registrar_sync_hours: float = 24.0
    search_cache_seconds: int = 300

    # Fallback yearly prices (UZS) used only until the first price sync has run.
    tld_prices: dict[str, Decimal] = {
        "uz": Decimal("60000"),
        "com": Decimal("165000"),
        "net": Decimal("185000"),
        "org": Decimal("175000"),
        "io": Decimal("520000"),
    }


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
