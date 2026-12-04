import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, TimestampMixin


def _values(enum_cls: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_cls]


class DomainStatus(enum.StrEnum):
    PENDING_REGISTRATION = "pending_registration"
    PENDING_TRANSFER = "pending_transfer"
    ACTIVE = "active"
    EXPIRED = "expired"
    SUSPENDED = "suspended"
    CANCELLED = "cancelled"


class JobOp(enum.StrEnum):
    """What the registrar has to do for a domain."""

    REGISTER = "register"
    TRANSFER = "transfer"
    RENEW = "renew"


class JobState(enum.StrEnum):
    """Progress of the current registrar job (``Domain.job_*``)."""

    AWAITING_PAYMENT = "awaiting_payment"  # ordered, invoice not paid yet
    QUEUED = "queued"  # paid: the worker submits it to the registrar
    SUBMITTED = "submitted"  # the registrar is working on it (async operation)
    DONE = "done"
    FAILED = "failed"  # needs staff: see last_error
    MANUAL = "manual"  # TLD sold by hand (e.g. .uz): staff registers it
    HELD = "held"  # automatic registration is switched off or not connected


class Provider(enum.StrEnum):
    AUTO = "auto"  # through the registrar API
    MANUAL = "manual"  # staff registers it with a local registry


class RecordType(enum.StrEnum):
    A = "A"
    AAAA = "AAAA"
    CNAME = "CNAME"
    MX = "MX"
    TXT = "TXT"
    NS = "NS"
    SRV = "SRV"
    CAA = "CAA"


class Domain(TimestampMixin, Base):
    __tablename__ = "domains"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    name: Mapped[str] = mapped_column(String(253), unique=True)
    tld: Mapped[str] = mapped_column(String(63), index=True)
    status: Mapped[DomainStatus] = mapped_column(
        Enum(DomainStatus, native_enum=False, length=32, values_callable=_values),
        default=DomainStatus.PENDING_REGISTRATION,
    )
    years: Mapped[int] = mapped_column(Integer, default=1)
    auto_renew: Mapped[bool] = mapped_column(default=True)
    nameservers: Mapped[list[str]] = mapped_column(JSON, default=list)
    registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # registrar job (see app.registrar)
    provider: Mapped[str] = mapped_column(String(16), default=Provider.AUTO)
    job_op: Mapped[str | None] = mapped_column(String(16), nullable=True)
    job_state: Mapped[str | None] = mapped_column(String(24), nullable=True, index=True)
    job_years: Mapped[int] = mapped_column(Integer, default=1)
    operation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    auth_code: Mapped[str | None] = mapped_column(String(64), nullable=True)  # transfer in
    # renewals paid while another job was running: sent once that job is over
    queued_renew_years: Mapped[int] = mapped_column(Integer, default=0)
    subscription_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    registrar_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    records: Mapped[list["DnsRecord"]] = relationship(
        back_populates="domain", cascade="all, delete-orphan", order_by="DnsRecord.created_at"
    )


class DnsRecord(TimestampMixin, Base):
    __tablename__ = "dns_records"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    domain_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("domains.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[RecordType] = mapped_column(
        Enum(RecordType, native_enum=False, length=8, values_callable=_values)
    )
    name: Mapped[str] = mapped_column(String(253))
    content: Mapped[str] = mapped_column(String(4096))
    ttl: Mapped[int] = mapped_column(Integer, default=3600)
    priority: Mapped[int | None] = mapped_column(Integer, nullable=True)

    domain: Mapped[Domain] = relationship(back_populates="records")


class TldPrice(TimestampMixin, Base):
    """One sellable zone: what it costs us and what the customer pays (per year, UZS).

    The selling price is computed (cost x exchange rate x markup, rounded up) unless staff
    typed a price by hand (``manual_*``). See app.pricing.
    """

    __tablename__ = "tld_prices"

    tld: Mapped[str] = mapped_column(String(63), primary_key=True)
    provider: Mapped[str] = mapped_column(String(16), default=Provider.AUTO)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=1000)
    # registrar cost for one year, USD (None: not offered by the registrar)
    cost_register: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    cost_renew: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    cost_transfer: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    cost_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # staff overrides
    markup_percent: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    manual_register: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    manual_renew: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    manual_transfer: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    # computed selling prices (UZS / year), refreshed by app.pricing.recompute
    price_register: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    price_renew: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    price_transfer: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)


class PricingSettings(TimestampMixin, Base):
    """Single row (id=1): how prices are computed and how the registrar is used."""

    __tablename__ = "pricing_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    markup_percent: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("15"))
    round_to: Mapped[int] = mapped_column(Integer, default=1000)
    rate_mode: Mapped[str] = mapped_column(String(8), default="cbu")  # cbu | manual
    manual_rate: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    cbu_rate: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    cbu_rate_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    auto_register: Mapped[bool] = mapped_column(Boolean, default=True)
    registrant_mode: Mapped[str] = mapped_column(String(16), default="company")
    company_contact: Mapped[dict] = mapped_column(JSON, default=dict)
    company_contact_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sync_requested: Mapped[bool] = mapped_column(Boolean, default=False)


class RegistrantContact(TimestampMixin, Base):
    """The customer's details as domain owner (used when registrant_mode = customer)."""

    __tablename__ = "registrant_contacts"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    registrar_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
