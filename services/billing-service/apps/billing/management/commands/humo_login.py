"""Create the Telegram session string used by ``run_humo_listener``.

Interactive (asks for the phone number, the login code and, if enabled, the
two-step verification password), so run it in a terminal:

    docker compose -f infrastructure/docker-compose.yml run --rm billing-service \
        python manage.py humo_login
"""

import asyncio

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from telethon import TelegramClient
from telethon.sessions import StringSession


async def _login(api_id: int, api_hash: str) -> tuple[str, str]:
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()  # prompts in the terminal
    try:
        me = await client.get_me()
        return client.session.save(), (me.username or me.phone or str(me.id))
    finally:
        await client.disconnect()


class Command(BaseCommand):
    help = "Sign in to Telegram once and print the HUMO_TG_SESSION string."

    def handle(self, *args, **options) -> None:
        if not settings.HUMO_TG_API_ID or not settings.HUMO_TG_API_HASH:
            raise CommandError("Set HUMO_TG_API_ID and HUMO_TG_API_HASH first (my.telegram.org).")
        session, account = asyncio.run(_login(settings.HUMO_TG_API_ID, settings.HUMO_TG_API_HASH))
        self.stdout.write(self.style.SUCCESS(f"Signed in as {account}."))
        self.stdout.write("Store this value as HUMO_TG_SESSION (it grants full account access):")
        self.stdout.write(session)
