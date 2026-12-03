"""Idempotently load the default xosting.net product catalogue.

Hosting ``features`` use one vocabulary that every front-end understands
(``null`` = unlimited)::

    disk_gb, bandwidth_gb, sites, mailboxes, databases, cpu_percent, ram_mb, inodes,
    ssl, free_domain, backup, litespeed, priority_support

The limits must match the ISPmanager presets and CloudLinux limits in
deploy/ispmanager/plans.tsv (deploy/ispmanager/check-plans.sh compares them live).
"""

from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.billing.models import Plan, ServiceType


def _hosting(code, name, monthly, yearly_per_month, sort_order, popular=False, **features):
    return {
        "code": code,
        "name": name,
        "service_type": ServiceType.HOSTING,
        "price": Decimal(monthly),
        "annual_price": Decimal(yearly_per_month) * 12,
        "period_months": 1,
        "sort_order": sort_order,
        "is_popular": popular,
        "features": {"ssl": True, "free_domain": False, "bandwidth_gb": None, **features},
    }


def _domain(code, name, price, sort_order):
    return {
        "code": code,
        "name": name,
        "service_type": ServiceType.DOMAIN,
        "price": Decimal(price),
        "annual_price": None,
        "period_months": 12,
        "sort_order": sort_order,
        "features": {},
    }


DEFAULT_PLANS = [
    _hosting(
        "hosting-start",
        "Start",
        "12000",
        "9600",
        1,
        disk_gb=10,
        inodes=150_000,
        sites=3,
        mailboxes=5,
        databases=3,
        cpu_percent=75,
        ram_mb=768,
        backup=False,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-business",
        "Business",
        "29000",
        "23200",
        2,
        popular=True,
        disk_gb=25,
        inodes=300_000,
        sites=10,
        mailboxes=25,
        databases=10,
        cpu_percent=125,
        ram_mb=1536,
        backup=True,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-premium",
        "Premium",
        "59000",
        "47200",
        3,
        disk_gb=60,
        inodes=600_000,
        sites=30,
        mailboxes=100,
        databases=30,
        cpu_percent=175,
        ram_mb=2560,
        backup=True,
        litespeed=True,
        priority_support=False,
    ),
    _hosting(
        "hosting-ultimate",
        "Ultimate",
        "99000",
        "79200",
        4,
        disk_gb=150,
        inodes=1_200_000,
        sites=None,
        mailboxes=None,
        databases=None,
        cpu_percent=250,
        ram_mb=4096,
        backup=True,
        litespeed=True,
        priority_support=True,
    ),
    {
        "code": "vps-1",
        "name": "VPS 1 vCPU / 2 GB",
        "service_type": ServiceType.VPS,
        "price": Decimal("149000"),
        "annual_price": None,
        "period_months": 1,
        "sort_order": 1,
        "features": {"vcpu": 1, "ram_gb": 2, "nvme_gb": 40},
    },
    _domain("domain-registration", "Domain registration", "45000", 1),
    _domain("domain-transfer", "Domain transfer", "45000", 2),
    _domain("domain-renewal", "Domain renewal", "45000", 3),
]

#: Codes shipped by earlier releases that are no longer sold.
RETIRED_PLANS = ["hosting-pro"]


class Command(BaseCommand):
    help = "Create or update the default plans."

    def handle(self, *args, **options) -> None:
        for spec in DEFAULT_PLANS:
            code = spec["code"]
            _, created = Plan.objects.update_or_create(
                code=code, defaults={k: v for k, v in spec.items() if k != "code"}
            )
            self.stdout.write(f"{'created' if created else 'updated'} {code}")
        retired = Plan.objects.filter(code__in=RETIRED_PLANS, is_active=True).update(
            is_active=False
        )
        if retired:
            self.stdout.write(f"retired {retired} plan(s)")
