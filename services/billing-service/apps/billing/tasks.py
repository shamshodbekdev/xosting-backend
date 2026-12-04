"""Celery tasks: thin, idempotent wrappers around the service layer."""

from celery import shared_task

from . import services, wallet


@shared_task(
    name="billing.generate_renewal_invoices",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def generate_renewal_invoices() -> int:
    return services.generate_renewal_invoices()


@shared_task(
    name="billing.process_overdue_invoices",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def process_overdue_invoices() -> dict[str, int]:
    return services.process_overdue_invoices()


@shared_task(
    name="billing.expire_cancelled_subscriptions",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def expire_cancelled_subscriptions() -> int:
    return services.expire_cancelled_subscriptions()


@shared_task(
    name="billing.expire_stale_topups",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def expire_stale_topups() -> int:
    return services.expire_stale_topups()


@shared_task(
    name="billing.expire_card_transfer_deposits",
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def expire_card_transfer_deposits() -> int:
    return wallet.expire_card_transfer_deposits()


@shared_task(name="billing.pump_hosting_events", ignore_result=True)
def pump_hosting_events() -> int:
    from . import hosting_events

    return hosting_events.pump()


@shared_task(name="billing.expire_unpaid_plan_changes", ignore_result=True)
def expire_unpaid_plan_changes() -> int:
    from . import plan_change

    return plan_change.expire_unpaid_changes()


@shared_task(name="billing.end_trials", ignore_result=True)
def end_trials() -> int:
    return services.end_trials()
