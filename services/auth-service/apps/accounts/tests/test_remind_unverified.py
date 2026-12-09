from io import StringIO

import pytest
from django.conf import settings
from django.core.management import call_command

from apps.accounts.models import Role, User

pytestmark = pytest.mark.django_db(transaction=True)


def _reminded(fake_redis):
    return [
        fields[b"user_id"].decode()
        for _, fields in fake_redis.xrange(settings.EVENTS_STREAM)
        if fields[b"type"] == b"user.email_verification_reminder"
    ]


def _run(*args):
    out = StringIO()
    call_command("remind_unverified", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def people(db):
    make = User.objects.create_user
    return {
        "todo": make(email="vali@gmail.com", password="x-Strong-12345"),
        "verified": make(email="ok@gmail.com", password="x-Strong-12345", email_verified=True),
        "inactive": make(email="off@gmail.com", password="x-Strong-12345", is_active=False),
        "staff": make(email="op@gmail.com", password="x-Strong-12345", role=Role.STAFF),
        "internal": make(email="me@xosting.net", password="x-Strong-12345"),
    }


def test_dry_run_lists_masked_addresses_and_sends_nothing(people, fake_redis):
    out = _run("--dry-run")
    assert "va***@gmail.com" in out and "vali@gmail.com" not in out
    assert "would send: 2" in out
    assert _reminded(fake_redis) == []


def test_only_unverified_active_customers_once(people, fake_redis):
    out = _run("--exclude-domain", "xosting.net")
    assert _reminded(fake_redis) == [str(people["todo"].pk)]
    assert "sent: 1, skipped: 1" in out
    assert "sent: 0, skipped: 2" in _run("--exclude-domain", "xosting.net")
    assert len(_reminded(fake_redis)) == 1
