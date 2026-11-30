"""Run the HUMO notification listener that auto-confirms card transfer deposits."""

import asyncio

from django.core.management.base import BaseCommand, CommandError
from humo_auto_pay import SessionError

from apps.billing.humo import HumoListener, ListenerFailed, ListenerNotConfigured


class Command(BaseCommand):
    help = "Listen to @HUMOcardbot notifications and credit matching HUMO deposits."

    def handle(self, *args, **options) -> None:
        try:
            listener = HumoListener()
        except ListenerNotConfigured as exc:
            raise CommandError(f"{exc}. See HUMO_* in .env.example.") from exc

        self.stdout.write(f"Watching HUMO cards ending {', '.join(sorted(listener.cards))}")
        try:
            asyncio.run(listener.run())
        except SessionError as exc:
            raise CommandError(
                f"Telegram session rejected ({exc}). Create a new one with "
                "`python manage.py humo_login` and update HUMO_TG_SESSION."
            ) from exc
        except ListenerFailed as exc:
            raise CommandError(str(exc)) from exc
        # A clean disconnect still exits non-zero so the container restarts it.
        raise CommandError("Disconnected from Telegram.")
