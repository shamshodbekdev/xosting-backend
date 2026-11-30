from django.conf import settings
from django.contrib import admin
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from . import wallet
from .models import CardTransfer, HumoAutoPaySettings


def _yes_no(value: bool) -> str:
    return format_html(
        '<img src="{}" alt="{}"> {}',
        f"{settings.STATIC_URL}admin/img/icon-{'yes' if value else 'no'}.svg",
        value,
        "Yes" if value else "No",
    )


@admin.register(HumoAutoPaySettings)
class HumoAutoPaySettingsAdmin(admin.ModelAdmin):
    """One-page switch: the changelist opens the single settings row."""

    fields = ["is_enabled", "status", "cards", "listener_credentials", "updated_at"]
    readonly_fields = ["status", "cards", "listener_credentials", "updated_at"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def changelist_view(self, request, extra_context=None):
        obj = HumoAutoPaySettings.load()
        return HttpResponseRedirect(
            reverse("admin:billing_humoautopaysettings_change", args=[obj.pk])
        )

    @admin.display(description="Active now")
    def status(self, obj: HumoAutoPaySettings) -> str:
        return _yes_no(wallet.card_transfers_enabled())

    @admin.display(description="Receiving cards (HUMO_CARDS)")
    def cards(self, obj: HumoAutoPaySettings) -> str:
        if not settings.HUMO_CARDS:
            return "Not configured: set HUMO_CARDS in the environment."
        return format_html_join(
            ", ", "<code>{}</code>", ((f"{c[:4]} **** **** {c[-4:]}",) for c in settings.HUMO_CARDS)
        )

    @admin.display(description="Listener credentials (HUMO_TG_*)")
    def listener_credentials(self, obj: HumoAutoPaySettings) -> str:
        configured = all(
            (settings.HUMO_TG_API_ID, settings.HUMO_TG_API_HASH, settings.HUMO_TG_SESSION)
        )
        return _yes_no(configured)


@admin.register(CardTransfer)
class CardTransferAdmin(admin.ModelAdmin):
    """Audit trail of transfers reported by @HUMOcardbot (read-only)."""

    list_display = [
        "received_at",
        "source",
        "card_last4",
        "amount",
        "currency",
        "status",
        "deposit",
    ]
    list_filter = ["source", "status", "received_at"]
    search_fields = ["card_last4", "amount", "deposit__number"]
    date_hierarchy = "received_at"
    list_select_related = ["deposit"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
