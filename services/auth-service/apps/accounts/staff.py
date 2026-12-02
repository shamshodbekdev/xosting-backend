"""User management for the admin panel: ``/api/v1/auth/users``.

* Staff (support/billing operators) and admins can list, create and edit
  customers, and suspend or delete them.
* Only admins can create or change staff/admin accounts or assign roles.
* Nobody can suspend, delete or demote their own account.

Deletion is soft: the account is deactivated, hidden from listings and its
sessions are revoked. Billing and support records keep referring to the same
user id, so history stays consistent.
"""

from __future__ import annotations

import logging

from django.contrib.auth import password_validation
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

from apps.core.events import publish_event

from .models import Role, User
from .notices import announce_staff_account, registration_payload
from .serializers import revoke_sessions

logger = logging.getLogger(__name__)

STAFF_ROLES = (Role.STAFF, Role.ADMIN)


class IsStaffRole(BasePermission):
    """Caller holds the staff or admin role."""

    message = "Staff access is required."

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and user.role in STAFF_ROLES)


def is_admin(user: User) -> bool:
    return user.role == Role.ADMIN


class ManagedUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        required=False,
        trim_whitespace=False,
        help_text="Optional. Without it the account has no usable password until reset.",
    )

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "role",
            "is_active",
            "email_verified",
            "date_joined",
            "last_login",
            "password",
        ]
        read_only_fields = ["id", "email_verified", "date_joined", "last_login"]

    def validate_email(self, value: str) -> str:
        value = value.strip().lower()
        existing = User.objects.filter(email__iexact=value)
        if self.instance is not None:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return value

    def validate(self, attrs: dict) -> dict:
        actor: User = self.context["request"].user
        target: User | None = self.instance
        role = attrs.get("role")

        touches_staff = (role in STAFF_ROLES) or (target is not None and target.role in STAFF_ROLES)
        if touches_staff and not is_admin(actor):
            raise PermissionDenied("Only administrators can manage staff accounts.")
        if target is not None and target.pk == actor.pk:
            if attrs.get("is_active") is False:
                raise PermissionDenied("You cannot suspend your own account.")
            if role is not None and role != actor.role:
                raise PermissionDenied("You cannot change your own role.")

        password = attrs.get("password")
        if password:
            candidate = target or User(**{k: v for k, v in attrs.items() if k != "password"})
            password_validation.validate_password(password, user=candidate)
        return attrs

    def create(self, validated_data: dict) -> User:
        password = validated_data.pop("password", None)
        role = validated_data.get("role", Role.CUSTOMER)
        user = User.objects.create_user(
            password=password, is_staff=role in STAFF_ROLES, **validated_data
        )
        if not password:
            user.set_unusable_password()
            user.save(update_fields=["password"])
        return user

    def update(self, instance: User, validated_data: dict) -> User:
        password = validated_data.pop("password", None)
        was_active = instance.is_active
        for field, value in validated_data.items():
            setattr(instance, field, value)
        if "role" in validated_data:
            instance.is_staff = instance.role in STAFF_ROLES
        if password:
            instance.set_password(password)
        instance.save()
        if password or (was_active and not instance.is_active) or "role" in validated_data:
            # Credentials, access or permissions changed: existing sessions end.
            revoke_sessions(instance)
        return instance


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("role", str, enum=[r.value for r in Role]),
            OpenApiParameter("is_active", bool),
            OpenApiParameter("search", str, description="Email, name or phone."),
            OpenApiParameter("ids", str, description="Comma-separated user ids."),
        ]
    )
)
class ManagedUserViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = ManagedUserSerializer
    permission_classes = [IsStaffRole]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self) -> QuerySet[User]:
        queryset = User.objects.filter(deleted_at__isnull=True)
        params = self.request.query_params
        if roles := [r for r in params.get("role", "").split(",") if r]:
            queryset = queryset.filter(role__in=roles)
        if (active := params.get("is_active")) in {"true", "false"}:
            queryset = queryset.filter(is_active=active == "true")
        if ids := [i for i in params.get("ids", "").split(",") if i]:
            queryset = queryset.filter(pk__in=ids)
        if search := params.get("search", "").strip():
            queryset = queryset.filter(
                Q(email__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(phone__icontains=search)
            )
        return queryset.order_by("-date_joined")

    @transaction.atomic
    def perform_create(self, serializer: ManagedUserSerializer) -> None:
        user = serializer.save()
        logger.info(
            "user created by staff",
            extra={"user_id": str(user.id), "actor_id": str(self.request.user.id)},
        )
        payload = registration_payload(user, by_staff=True)
        publish_event("user.registered", user_id=str(user.id), payload=payload)
        if user.role in STAFF_ROLES:
            announce_staff_account(user, self.request.user, promoted=False)

    @transaction.atomic
    def perform_update(self, serializer: ManagedUserSerializer) -> None:
        was_staff = serializer.instance.role in STAFF_ROLES
        user = serializer.save()
        if user.role in STAFF_ROLES and not was_staff:
            announce_staff_account(user, self.request.user, promoted=True)
        logger.info(
            "user updated by staff",
            extra={"user_id": str(user.id), "actor_id": str(self.request.user.id)},
        )

    @transaction.atomic
    def perform_destroy(self, instance: User) -> None:
        actor: User = self.request.user
        if instance.pk == actor.pk:
            raise PermissionDenied("You cannot delete your own account.")
        if instance.role in STAFF_ROLES and not is_admin(actor):
            raise PermissionDenied("Only administrators can manage staff accounts.")
        instance.is_active = False
        instance.deleted_at = timezone.now()
        instance.save(update_fields=["is_active", "deleted_at", "updated_at"])
        revoke_sessions(instance)
        logger.info(
            "user deleted by staff", extra={"user_id": str(instance.id), "actor_id": str(actor.id)}
        )
