import hashlib
import logging

from django.contrib.auth import password_validation
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenObtainSerializer
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from .models import User
from .session import CLIENTS, REMEMBER_CLAIM

logger = logging.getLogger(__name__)

#: A rotated refresh token may be presented again for this long (concurrent
#: tabs refreshing at the same moment) and receives the same new pair.
ROTATION_GRACE_SECONDS = 30


def issue_tokens(user: User) -> dict[str, str]:
    refresh = XostingTokenObtainPairSerializer.get_token(user)
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


def issue_refresh(user: User, *, remember: bool = False) -> RefreshToken:
    """Mint a refresh token carrying the current identity claims."""
    refresh = XostingTokenObtainPairSerializer.get_token(user)
    refresh[REMEMBER_CLAIM] = bool(remember)
    return refresh


def revoke_sessions(user: User) -> None:
    """Blacklist every outstanding refresh token of ``user``."""
    outstanding = OutstandingToken.objects.filter(user=user).exclude(blacklistedtoken__isnull=False)
    BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=token) for token in outstanding], ignore_conflicts=True
    )


def _grace_key(raw: str) -> str:
    return "auth:rotated:" + hashlib.sha256(raw.encode()).hexdigest()


def _cache_get(key: str):
    try:
        return cache.get(key)
    except Exception:  # cache outage: no grace window, rotation still works
        logger.warning("rotation grace cache unavailable", exc_info=True)
        return None


def _cache_set(key: str, value) -> None:
    try:
        cache.set(key, value, ROTATION_GRACE_SECONDS)
    except Exception:
        logger.warning("rotation grace cache unavailable", exc_info=True)


def rotate_refresh(raw: str) -> tuple[User, dict[str, str], bool]:
    """Exchange a refresh token for a new pair minted from the *current* user.

    Unlike SimpleJWT's refresh (which copies claims from the old token), the
    new tokens reflect the user's present role and status, and a deactivated
    or deleted account cannot refresh at all. Raises ``TokenError``.
    """
    key = _grace_key(raw)
    try:
        old = RefreshToken(raw)
    except TokenError:
        cached = _cache_get(key)
        if cached is None:
            raise
        user = User.objects.filter(
            pk=cached["sub"], is_active=True, deleted_at__isnull=True
        ).first()
        if user is None:
            raise
        return user, {"access": cached["access"], "refresh": cached["refresh"]}, cached["remember"]

    user = User.objects.filter(pk=old["sub"], is_active=True, deleted_at__isnull=True).first()
    if user is None:
        raise TokenError("Account is inactive.")
    remember = bool(old.get(REMEMBER_CLAIM, False))
    old.blacklist()
    new = issue_refresh(user, remember=remember)
    tokens = {"access": str(new.access_token), "refresh": str(new)}
    _cache_set(key, {"sub": str(user.pk), "remember": remember, **tokens})
    return user, tokens, remember


class BrowserLoginSerializer(TokenObtainSerializer):
    """Credentials check for browser clients; tokens are minted by the view."""

    token_class = RefreshToken
    client = serializers.ChoiceField(choices=sorted(CLIENTS))
    remember = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict) -> dict:
        super().validate(attrs)  # authenticates and sets ``self.user``
        if self.user.deleted_at is not None:
            raise serializers.ValidationError("No active account found with the given credentials")
        return attrs


class XostingTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Adds identity claims so resource services can authorise without a DB lookup.

    Claims are set on the refresh token and therefore copied into every access
    token minted from it.
    """

    @classmethod
    def get_token(cls, user: User) -> RefreshToken:
        token = super().get_token(user)
        token["email"] = user.email
        token["role"] = user.role
        token["is_staff"] = user.role in ("staff", "admin")
        token["email_verified"] = bool(user.email_verified)
        return token


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "telegram_chat_id",
            "role",
            "is_active",
            "email_verified",
            "date_joined",
        ]
        # is_active is reported so clients can show a blocked account (the admin panel
        # refuses sign-in without it) but only staff may change it, via /users/<id>.
        read_only_fields = ["id", "email", "role", "is_active", "email_verified", "date_joined"]


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    class Meta:
        model = User
        fields = ["email", "password", "first_name", "last_name", "phone"]

    def validate_email(self, value: str) -> str:
        value = value.lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def validate(self, attrs: dict) -> dict:
        candidate = User(**{k: v for k, v in attrs.items() if k != "password"})
        password_validation.validate_password(attrs["password"], user=candidate)
        return attrs

    def create(self, validated_data: dict) -> User:
        return User.objects.create_user(**validated_data)


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_current_password(self, value: str) -> str:
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value: str) -> str:
        password_validation.validate_password(value, user=self.context["request"].user)
        return value


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs: dict) -> dict:
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_str
        from django.utils.http import urlsafe_base64_decode

        invalid = serializers.ValidationError(
            {"token": "This password reset link is invalid or has expired."}
        )
        try:
            user = User.objects.get(
                pk=force_str(urlsafe_base64_decode(attrs["uid"])), is_active=True
            )
        except (User.DoesNotExist, ValueError, TypeError, OverflowError, DjangoValidationError):
            raise invalid from None
        if not default_token_generator.check_token(user, attrs["token"]):
            raise invalid
        password_validation.validate_password(attrs["new_password"], user=user)
        attrs["user"] = user
        return attrs


class LogoutSerializer(serializers.Serializer):
    #: Optional for browser clients, whose refresh token is read from the cookie.
    refresh = serializers.CharField(required=False)
    client = serializers.ChoiceField(choices=sorted(CLIENTS), required=False)

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("refresh") and not attrs.get("client"):
            raise serializers.ValidationError({"refresh": "This field is required."})
        return attrs


class UserContactSerializer(serializers.ModelSerializer):
    """Minimal projection used by notification-service."""

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "telegram_chat_id",
            "is_active",
            "email_verified",
            "role",
        ]
