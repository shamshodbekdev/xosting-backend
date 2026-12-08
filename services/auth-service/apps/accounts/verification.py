"""E-mail confirmation by a 6-digit code.

``send_code`` issues a new code (the previous ones stop working) and publishes
``user.email_verification_requested`` for the notification service to e-mail it;
``confirm`` checks a code and marks the address verified.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.events import publish_event

from .models import EmailCode, User

logger = logging.getLogger(__name__)


class VerificationError(Exception):
    """``code`` is machine readable; ``extra`` goes to the client as is."""

    def __init__(self, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def _hash(code_id_salt: str, code: str) -> str:
    key = settings.SECRET_KEY.encode()
    return hmac.new(key, f"{code_id_salt}:{code}".encode(), hashlib.sha256).hexdigest()


def resend_in(user: User, now=None) -> int:
    """Seconds until another code may be sent (0 = now)."""
    now = now or timezone.now()
    last = user.email_codes.order_by("-created_at").first()
    if last is None:
        return 0
    wait = settings.EMAIL_CODE_RESEND_SECONDS - (now - last.created_at).total_seconds()
    return max(0, int(wait + 0.999))


@transaction.atomic
def send_code(user: User) -> EmailCode:
    """Issue and e-mail a new code. Raises ``VerificationError`` (already/too_soon/too_many)."""
    user = User.objects.select_for_update().get(pk=user.pk)
    if user.email_verified:
        raise VerificationError("already_verified", "This e-mail is already confirmed.")
    now = timezone.now()
    wait = resend_in(user, now)
    if wait:
        raise VerificationError(
            "too_soon", f"Wait {wait} s before asking for a new code.", retry_after=wait
        )
    today = user.email_codes.filter(created_at__gte=now - timedelta(days=1)).count()
    if today >= settings.EMAIL_CODE_DAILY_LIMIT:
        raise VerificationError(
            "too_many", "Too many codes today. Try again tomorrow or contact support."
        )
    user.email_codes.filter(used_at__isnull=True).update(used_at=now)  # old codes stop working
    code = f"{secrets.randbelow(10**6):06d}"
    salt = secrets.token_hex(8)
    record = EmailCode.objects.create(
        user=user,
        email=user.email,
        code_hash=f"{salt}${_hash(salt, code)}",
        expires_at=now + timedelta(minutes=settings.EMAIL_CODE_TTL_MINUTES),
    )
    publish_event(
        "user.email_verification_requested",
        user_id=str(user.id),
        payload={"code": code, "valid_minutes": settings.EMAIL_CODE_TTL_MINUTES},
    )
    logger.info("email code sent", extra={"user_id": str(user.id)})
    return record


def confirm(user: User, code: str) -> User:
    """Check ``code``; on success the address is verified. Raises ``VerificationError``.

    The error is raised after the transaction commits, so wrong attempts stay counted.
    """
    result = _check(user, code)
    if isinstance(result, VerificationError):
        raise result
    return result


@transaction.atomic
def _check(user: User, code: str) -> User | VerificationError:
    user = User.objects.select_for_update().get(pk=user.pk)
    if user.email_verified:
        return user
    now = timezone.now()
    record = (
        user.email_codes.select_for_update()
        .filter(used_at__isnull=True, email=user.email)
        .order_by("-created_at")
        .first()
    )
    if record is None:
        return VerificationError("no_code", "Ask for a code first.")
    if record.expires_at <= now:
        return VerificationError("expired", "The code has expired. Ask for a new one.")
    if record.attempts >= settings.EMAIL_CODE_MAX_ATTEMPTS:
        return VerificationError("locked", "Too many wrong attempts. Ask for a new code.")
    salt, _, digest = record.code_hash.partition("$")
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != 6 or not hmac.compare_digest(digest, _hash(salt, code)):
        record.attempts += 1
        record.save(update_fields=["attempts"])
        left = settings.EMAIL_CODE_MAX_ATTEMPTS - record.attempts
        if left <= 0:
            return VerificationError("locked", "Too many wrong attempts. Ask for a new code.")
        return VerificationError("wrong", "The code is not correct.", attempts_left=left)
    record.used_at = now
    record.save(update_fields=["used_at"])
    user.email_verified = True
    user.save(update_fields=["email_verified", "updated_at"])
    publish_event("user.email_verified", user_id=str(user.id), payload={"email": user.email})
    logger.info("email verified", extra={"user_id": str(user.id)})
    return user
