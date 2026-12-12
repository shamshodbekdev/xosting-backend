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
        "hosting-nano",
        "Nano",
        "5000",
        "4000",
        1,
        disk_gb=2,
        inodes=50_000,
        sites=1,
        mailboxes=1,
        databases=1,
        cpu_percent=50,
        ram_mb=512,
        backup=False,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-mini",
        "Mini",
        "8000",
        "6400",
        2,
        disk_gb=5,
        inodes=100_000,
        sites=2,
        mailboxes=3,
        databases=2,
        cpu_percent=50,
        ram_mb=512,
        backup=False,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-start",
        "Start",
        "12000",
        "9600",
        3,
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
        "hosting-plus",
        "Plus",
        "15000",
        "12000",
        4,
        disk_gb=15,
        inodes=200_000,
        sites=5,
        mailboxes=10,
        databases=5,
        cpu_percent=100,
        ram_mb=1024,
        backup=True,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-standard",
        "Standard",
        "20000",
        "16000",
        5,
        popular=True,
        disk_gb=20,
        inodes=250_000,
        sites=8,
        mailboxes=15,
        databases=8,
        cpu_percent=100,
        ram_mb=1280,
        backup=True,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-smart",
        "Smart",
        "30000",
        "24000",
        6,
        disk_gb=30,
        inodes=300_000,
        sites=12,
        mailboxes=30,
        databases=12,
        cpu_percent=125,
        ram_mb=1536,
        backup=True,
        litespeed=False,
        priority_support=False,
    ),
    _hosting(
        "hosting-expert",
        "Expert",
        "45000",
        "36000",
        7,
        disk_gb=45,
        inodes=450_000,
        sites=20,
        mailboxes=60,
        databases=20,
        cpu_percent=150,
        ram_mb=2048,
        backup=True,
        litespeed=True,
        priority_support=False,
    ),
    _hosting(
        "hosting-max",
        "Max",
        "70000",
        "56000",
        8,
        disk_gb=70,
        inodes=700_000,
        sites=35,
        mailboxes=120,
        databases=35,
        cpu_percent=175,
        ram_mb=2560,
        backup=True,
        litespeed=True,
        priority_support=False,
    ),
    _hosting(
        "hosting-mega",
        "Mega",
        "85000",
        "68000",
        9,
        disk_gb=100,
        inodes=900_000,
        sites=60,
        mailboxes=250,
        databases=60,
        cpu_percent=200,
        ram_mb=3072,
        backup=True,
        litespeed=True,
        priority_support=True,
    ),
    _hosting(
        "hosting-ultra",
        "Ultra",
        "100000",
        "80000",
        10,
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
RETIRED_PLANS = [
    "hosting-pro",
    # 2026-12-12: replaced by the ten plans above. Customers already on them keep the plan,
    # its price and its limits (renewals do not need an active plan) until they change plan.
    "hosting-business",
    "hosting-premium",
    "hosting-ultimate",
]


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
