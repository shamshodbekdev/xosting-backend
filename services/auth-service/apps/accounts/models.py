import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone


class Role(models.TextChoices):
    CUSTOMER = "customer", "Customer"
    STAFF = "staff", "Support staff"
    ADMIN = "admin", "Administrator"


class UserManager(BaseUserManager["User"]):
    use_in_migrations = True

    def _create_user(self, email: str, password: str | None, **extra_fields) -> "User":
        if not email:
            raise ValueError("Email is required")
        user = self.model(email=self.normalize_email(email).lower(), **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra_fields) -> "User":
        extra_fields.setdefault("role", Role.CUSTOMER)
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email: str, password: str | None = None, **extra_fields) -> "User":
        extra_fields.update(role=Role.ADMIN, is_staff=True, is_superuser=True)
        user = self._create_user(email, password, **extra_fields)
        # ``createsuperuser`` (xostingctl superuser): no actor in the panel.
        from apps.core.events import publish_event

        publish_event(
            "staff.created",
            user_id=str(user.id),
            payload={
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role,
                "promoted": False,
                "actor_id": "",
                "actor_email": "createsuperuser",
            },
        )
        return user


class User(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    telegram_chat_id = models.CharField(max_length=32, blank=True)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.CUSTOMER)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False, help_text="Can log into the Django admin.")
    email_verified = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(
        null=True, blank=True, help_text="Soft-deleted by staff: hidden and unable to sign in."
    )

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    class Meta:
        ordering = ["-date_joined"]
        indexes = [models.Index(fields=["role"])]

    def __str__(self) -> str:
        return self.email

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class EmailCode(models.Model):
    """A 6-digit code sent to confirm that the account's e-mail belongs to its owner.

    Only a keyed hash is stored. The newest unused code is the valid one; it expires
    after ``EMAIL_CODE_TTL_MINUTES`` and after ``EMAIL_CODE_MAX_ATTEMPTS`` wrong guesses.
    """

    # DB_CASCADE: the database itself drops the codes with the user (raw SQL clean-ups too)
    user = models.ForeignKey(User, on_delete=models.DB_CASCADE, related_name="email_codes")
    email = models.EmailField(help_text="Address the code was sent to.")
    code_hash = models.CharField(max_length=128, help_text="salt$hmac-sha256")
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "created_at"])]

    def __str__(self) -> str:
        return f"code for {self.email} ({self.created_at:%Y-%m-%d %H:%M})"
