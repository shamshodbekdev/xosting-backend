"""Give one customer a free hosting trial.

    python manage.py grant_trial XN-41BA80 --user-id <uuid> [--plan hosting-start] [--hours 24]

The client code shown in the dashboard (XN- + the first six hex digits of the user id)
names the customer; billing has no user table, so the full user id is passed too and
must match the code. The hosting is ordered on the next free xsN.xosting.net address
unless --domain is given. See services.grant_trial / services.end_trials.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.billing import services
from apps.billing.models import Plan


class Command(BaseCommand):
    help = "Give a customer a free hosting trial (suspended when it ends)."

    def add_arguments(self, parser) -> None:
        parser.add_argument("client_code", help="XN-xxxxxx as shown in the dashboard")
        parser.add_argument("--user-id", required=True, help="the customer's full user id")
        parser.add_argument("--plan", default="hosting-start")
        parser.add_argument("--hours", type=int, default=24)
        parser.add_argument("--domain", default="xs.xosting.net")

    def handle(self, *args, **opts) -> None:
        try:
            user_id = str(uuid.UUID(opts["user_id"]))
        except ValueError as exc:
            raise CommandError("--user-id is not a UUID") from exc
        code = opts["client_code"].strip().upper()
        expected = "XN-" + user_id.replace("-", "")[:6].upper()
        if code != expected:
            raise CommandError(f"{code} does not match this user id ({expected})")
        plan = Plan.objects.filter(code=opts["plan"]).first()
        if plan is None:
            raise CommandError(f"no plan {opts['plan']}")
        try:
            sub = services.grant_trial(
                user_id, plan, hours=opts["hours"], resource_ref=opts["domain"]
            )
        except services.BillingError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"trial {sub.id}: {plan.name} for {code} until "
            f"{sub.current_period_end.isoformat()} (UTC)"
        )
