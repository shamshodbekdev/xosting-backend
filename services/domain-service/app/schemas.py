import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import DomainStatus, RecordType
from .rdap import Availability
from .validation import is_hostname, validate_record


class TldPrice(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tld: str
    price_per_year: Decimal  # registration, first year (kept for older clients)
    register_: Decimal = Field(alias="register")
    renew: Decimal
    transfer: Decimal | None
    currency: str = "UZS"


class AvailabilityOut(BaseModel):
    domain: str
    status: Availability
    price_per_year: Decimal | None


class SearchResult(BaseModel):
    domain: str
    tld: str
    # available | taken | premium | unknown
    model_config = ConfigDict(populate_by_name=True)

    status: str
    register_: Decimal | None = Field(alias="register")
    renew: Decimal | None
    transfer: Decimal | None


class SearchOut(BaseModel):
    query: str
    label: str
    exact: SearchResult | None
    results: list[SearchResult]
    currency: str = "UZS"


def _check_nameservers(value: list[str] | None) -> list[str] | None:
    if value is None:
        return value
    cleaned = [ns.strip().lower().rstrip(".") for ns in value]
    if not 2 <= len(cleaned) <= 13:
        raise ValueError("Provide between 2 and 13 nameservers.")
    if len(set(cleaned)) != len(cleaned) or not all(is_hostname(ns) for ns in cleaned):
        raise ValueError("Nameservers must be unique, valid hostnames.")
    return cleaned


class DomainCreate(BaseModel):
    name: str = Field(examples=["mening-saytim.uz"])
    years: int = Field(1, ge=1, le=10)
    auto_renew: bool = True
    nameservers: list[str] | None = None
    action: Literal["register", "transfer"] = "register"
    auth_code: str | None = Field(None, max_length=64)

    _ns = field_validator("nameservers")(_check_nameservers)


class DomainUpdate(BaseModel):
    auto_renew: bool | None = None
    nameservers: list[str] | None = None

    _ns = field_validator("nameservers")(_check_nameservers)


class DomainOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    tld: str
    status: DomainStatus
    years: int
    auto_renew: bool
    nameservers: list[str]
    registered_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    # plain-language progress for the dashboard (app.registrar.customer_stage)
    stage: str = "active"
    action: str | None = None  # register | transfer | renew while a job runs
    renew_price: Decimal | None = None


class ContactIn(BaseModel):
    """The domain owner's details, as the registry needs them."""

    first_name: str = Field(min_length=1, max_length=125)
    last_name: str = Field(min_length=1, max_length=125)
    organization: str | None = Field(None, max_length=255)
    email: str = Field(min_length=3, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: str = Field(min_length=7, max_length=20)
    country: str = Field("UZ", pattern=r"^[A-Za-z]{2}$")
    city: str = Field(min_length=1, max_length=255)
    address: str = Field(min_length=1, max_length=255)
    postal_code: str | None = Field(None, max_length=16)

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) == 9:  # local Uzbek number: 90 123 45 67
            digits = "998" + digits
        if not 10 <= len(digits) <= 15:
            raise ValueError("Phone number is not valid.")
        return "+" + digits

    def registry_format(self) -> dict:
        digits = self.phone.lstrip("+")
        code = next((c for c in ("998", "7", "1") if digits.startswith(c)), digits[:3])
        data = {
            "firstName": self.first_name.strip(),
            "lastName": self.last_name.strip(),
            "email": self.email.strip(),
            "address1": self.address.strip(),
            "city": self.city.strip(),
            "country": self.country.upper(),
            "phone": f"+{code}.{digits[len(code) :]}",
        }
        if self.organization:
            data["organization"] = self.organization.strip()
        if self.postal_code:
            data["postalCode"] = self.postal_code.strip()
        return data


class ContactOut(BaseModel):
    required: bool  # the next order needs the owner's details
    contact: ContactIn | None


class AuthCodeOut(BaseModel):
    domain: str
    auth_code: str


class RecordIn(BaseModel):
    type: RecordType
    name: str = Field("@", max_length=253)
    content: str = Field(min_length=1, max_length=4096)
    ttl: int = Field(3600, ge=60, le=86400)
    priority: int | None = Field(None, ge=0, le=65535)

    @model_validator(mode="after")
    def _validate(self) -> "RecordIn":
        self.name = self.name.strip().lower()
        self.content = validate_record(self.type.value, self.name, self.content, self.priority)
        return self


class RecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: RecordType
    name: str
    content: str
    ttl: int
    priority: int | None
