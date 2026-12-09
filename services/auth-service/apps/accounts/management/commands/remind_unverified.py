"""Remind customers who never confirmed their e-mail address.

One e-mail per customer: the reminder links to the confirmation page, which sends a
fresh code when it is opened (a code in a bulk e-mail would expire before it is read).
A customer reminded within ``--skip-days`` is skipped, so a repeated run sends nothing.

    python manage.py remind_unverified --dry-run
    python manage.py remind_unverified
"""

from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.accounts.models import Role, User
from apps.core.events import publish_event

EVENT = "user.email_verification_reminder"


def _mask(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:2]}***@{domain}"


class Command(BaseCommand):
    help = "E-mail every active, unverified customer a link to confirm the address."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="only list who would get it")
        parser.add_argument("--skip-days", type=int, default=7)
        parser.add_argument(
            "--exclude-domain",
            action="append",
            default=[],
            help="skip addresses at this domain (repeatable)",
        )

    def handle(self, *args, dry_run: bool, skip_days: int, exclude_domain: list[str], **_):
        users = User.objects.filter(
            is_active=True, email_verified=False, is_staff=False, role=Role.CUSTOMER
        ).order_by("date_joined")
        excluded = {d.lower().lstrip("@") for d in exclude_domain}
        sent = skipped = 0
        for user in users:
            domain = user.email.rsplit("@", 1)[-1].lower()
            key = f"auth:verify-reminder:{user.pk}"
            if domain in excluded or cache.get(key):
                skipped += 1
                continue
            self.stdout.write(f"{'would send' if dry_run else 'send'}: {_mask(user.email)}")
            if dry_run:
                sent += 1
                continue
            with transaction.atomic():
                publish_event(EVENT, user_id=str(user.pk), payload={"email": user.email})
            cache.set(key, 1, timeout=int(timedelta(days=skip_days).total_seconds()))
            sent += 1
        verb = "would send" if dry_run else "sent"
        self.stdout.write(self.style.SUCCESS(f"{verb}: {sent}, skipped: {skipped}"))
