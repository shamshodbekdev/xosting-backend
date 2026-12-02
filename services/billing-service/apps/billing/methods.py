"""Which deposit methods customers can use right now, and their amount limits.

``WALLET_DEPOSIT_METHODS`` lists the methods the business offers (default: CHECKOUT.UZ
and HUMO card transfers). On top of that:

* an online method is offered only while its own provider, or the fallback aggregator
  (``WALLET_FALLBACK_PROVIDER``), is active, so a disabled provider never shows up as a
  button that fails;
* HUMO is an auto-confirmed transfer when HUMO Auto Pay is configured and switched on,
  otherwise a manual transfer with a receipt;
* the amount limits are the wallet's, narrowed by the provider's own (CHECKOUT.UZ takes
  at most 10 000 000 so'm per payment).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings

from . import wallet
from .models import Deposit

ONLINE = "online"
TRANSFER = "transfer"  # money sent to our card / wallet


@dataclass(frozen=True)
class MethodOption:
    method: str
    kind: str  # ONLINE or TRANSFER
    auto_confirm: bool
    min_amount: Decimal
    max_amount: Decimal
    provider: str | None = None  # the provider an online top-up opens

    def as_dict(self) -> dict:
        return {
            "method": self.method,
            "kind": self.kind,
            "auto_confirm": self.auto_confirm,
            "min_amount": self.min_amount,
            "max_amount": self.max_amount,
        }


def _online_provider(method: str):
    """(key, provider class) that would take an online top-up of ``method``, or None."""
    from apps.payments.models import PaymentProvider
    from apps.payments.registry import provider_classes

    classes = provider_classes()
    candidates = [method]
    if settings.WALLET_FALLBACK_PROVIDER and method != settings.WALLET_FALLBACK_PROVIDER:
        candidates.append(settings.WALLET_FALLBACK_PROVIDER)
    active = set(
        PaymentProvider.objects.filter(key__in=candidates, is_active=True).values_list(
            "key", flat=True
        )
    )
    for key in candidates:
        if key in active and key in classes:
            return key, classes[key]
    return None


def _limits(provider_class=None) -> tuple[Decimal, Decimal]:
    low, high = settings.WALLET_MIN_DEPOSIT, settings.WALLET_MAX_DEPOSIT
    if provider_class is not None:
        if provider_class.min_amount is not None:
            low = max(low, provider_class.min_amount)
        if provider_class.max_amount is not None:
            high = min(high, provider_class.max_amount)
    return low, high


def option_for(method: str) -> MethodOption | None:
    """How ``method`` works right now, or None when customers cannot use it."""
    if method not in settings.WALLET_DEPOSIT_METHODS or method not in Deposit.Method.values:
        return None
    if method in Deposit.ONLINE_METHODS:
        found = _online_provider(method)
        if found is None:
            return None
        key, provider_class = found
        low, high = _limits(provider_class)
        return MethodOption(method, ONLINE, True, low, high, provider=key)
    low, high = _limits()
    auto = method == Deposit.Method.HUMO and wallet.card_transfers_enabled()
    return MethodOption(method, TRANSFER, auto, low, high)


def available() -> list[MethodOption]:
    """Every usable method, in the configured order."""
    return [option for m in settings.WALLET_DEPOSIT_METHODS if (option := option_for(m))]
