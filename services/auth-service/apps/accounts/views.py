import logging

from django.conf import settings
from django.contrib.auth.models import update_last_login
from django.db import transaction
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema
from rest_framework import generics, permissions, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.core.events import publish_event
from apps.core.permissions import IsInternalService

from . import session, verification
from .models import User
from .notices import announce_staff_login, registration_payload
from .serializers import (
    BrowserLoginSerializer,
    ChangePasswordSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    RegisterSerializer,
    UserContactSerializer,
    UserSerializer,
    issue_refresh,
    issue_tokens,
    revoke_sessions,
    rotate_refresh,
)

logger = logging.getLogger(__name__)


class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []
    throttle_scope = "register"

    @transaction.atomic
    def create(self, request, *args, **kwargs) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        publish_event("user.registered", user_id=str(user.id), payload=registration_payload(user))
        logger.info("user registered", extra={"user_id": str(user.id)})
        transaction.on_commit(lambda: _send_first_code(user))

        client = session.client_from_request(request)
        if client is not None and client.allowed_roles is None:
            refresh = issue_refresh(user, remember=session.wants_remember(request))
            response = Response(
                {
                    "user": UserSerializer(user).data,
                    "tokens": {"access": str(refresh.access_token)},
                },
                status=status.HTTP_201_CREATED,
            )
            session.set_refresh_cookie(
                response, client, str(refresh), remember=session.wants_remember(request)
            )
            return response
        return Response(
            {"user": UserSerializer(user).data, "tokens": issue_tokens(user)},
            status=status.HTTP_201_CREATED,
        )


def _send_first_code(user: User) -> None:
    try:
        verification.send_code(user)
    except Exception:  # the customer can ask again from the page
        logger.exception("first email code not sent", extra={"user_id": str(user.id)})


def _verification_error(exc: verification.VerificationError) -> Response:
    code = status.HTTP_429_TOO_MANY_REQUESTS if exc.code in ("too_soon", "too_many") else 400
    if exc.code == "already_verified":
        code = status.HTTP_409_CONFLICT
    response = Response(
        {"error": {"code": exc.code, "message": exc.message, "details": exc.extra or None}},
        status=code,
    )
    if "retry_after" in exc.extra:
        response["Retry-After"] = str(exc.extra["retry_after"])
    return response


class EmailCodeSendView(APIView):
    """E-mail a new 6-digit confirmation code to the signed-in user's address."""

    throttle_scope = "email_code"

    @extend_schema(request=None, responses={202: None})
    def post(self, request) -> Response:
        try:
            verification.send_code(request.user)
        except verification.VerificationError as exc:
            return _verification_error(exc)
        return Response(
            {
                "sent_to": request.user.email,
                "valid_minutes": settings.EMAIL_CODE_TTL_MINUTES,
                "resend_in": settings.EMAIL_CODE_RESEND_SECONDS,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(responses={200: None})
    def get(self, request) -> Response:
        """Whether the address is confirmed and when a new code may be asked for."""
        return Response(
            {
                "email": request.user.email,
                "email_verified": request.user.email_verified,
                "resend_in": verification.resend_in(request.user),
            }
        )


class EmailVerifyView(APIView):
    """Confirm the address with the code. Browser clients get a fresh session whose
    token says ``email_verified``; API clients get a new token pair."""

    throttle_scope = "email_code"

    @extend_schema(request=None, responses={200: UserSerializer})
    def post(self, request) -> Response:
        try:
            user = verification.confirm(request.user, request.data.get("code", ""))
        except verification.VerificationError as exc:
            return _verification_error(exc)
        client = session.client_from_request(request)
        if client is not None:
            remember = session.wants_remember(request)
            refresh = issue_refresh(user, remember=remember)
            response = Response(
                {"user": UserSerializer(user).data, "access": str(refresh.access_token)}
            )
            session.set_refresh_cookie(response, client, str(refresh), remember=remember)
            return response
        return Response({"user": UserSerializer(user).data, "tokens": issue_tokens(user)})


class LoginView(TokenObtainPairView):
    """Issue a token pair.

    With ``"client": "customer" | "admin"`` (browser front-ends) the refresh
    token is returned as an HttpOnly cookie instead of in the body; the admin
    client additionally requires a staff or admin role.
    """

    throttle_scope = "login"

    def post(self, request, *args, **kwargs) -> Response:
        client = session.client_from_request(request)
        if client is None:
            response = super().post(request, *args, **kwargs)
            if response.status_code == status.HTTP_200_OK:
                email = str(request.data.get(User.USERNAME_FIELD, "")).strip()
                user = User.objects.filter(email__iexact=email).first()
                if user is not None:
                    announce_staff_login(request, user, client="api")
            return response

        serializer = BrowserLoginSerializer(data=request.data, context={"request": request})
        try:
            serializer.is_valid(raise_exception=True)
        except TokenError as exc:
            raise InvalidToken(exc.args[0]) from exc
        user: User = serializer.user
        if client.allowed_roles is not None and user.role not in client.allowed_roles:
            raise PermissionDenied("This account is not allowed to sign in here.")

        remember = serializer.validated_data["remember"]
        refresh = issue_refresh(user, remember=remember)
        update_last_login(None, user)
        announce_staff_login(request, user, client=client.name)
        response = Response({"access": str(refresh.access_token)})
        session.set_refresh_cookie(response, client, str(refresh), remember=remember)
        return response


class RefreshView(TokenRefreshView):
    """Rotate a refresh token. Browser clients send no token: it comes from the cookie."""

    throttle_scope = "refresh"

    def post(self, request, *args, **kwargs) -> Response:
        client = session.client_from_request(request)
        if client is None:
            return super().post(request, *args, **kwargs)

        raw = session.refresh_from_cookie(request, client)
        try:
            if not raw:
                raise AuthenticationFailed("No active session.", code="not_authenticated")
            user, refresh, remember = rotate_refresh(raw)
            if client.allowed_roles is not None and user.role not in client.allowed_roles:
                raise PermissionDenied("This account is not allowed to sign in here.")
        except TokenError as exc:
            response = Response(
                {
                    "error": {
                        "code": "token_not_valid",
                        "message": "Session expired. Please sign in again.",
                        "details": None,
                    }
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )
            session.clear_refresh_cookie(response, client)
            logger.info("browser session refresh rejected", extra={"reason": str(exc)})
            return response

        response = Response({"access": refresh["access"]})
        session.set_refresh_cookie(response, client, refresh["refresh"], remember=remember)
        return response


class LogoutView(APIView):
    @extend_schema(request=LogoutSerializer, responses={205: None})
    def post(self, request) -> Response:
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        client = session.client_from_request(request)
        raw = serializer.validated_data.get("refresh") or (
            session.refresh_from_cookie(request, client) if client else None
        )
        response = Response(status=status.HTTP_205_RESET_CONTENT)
        if client is not None:
            session.clear_refresh_cookie(response, client)
        if not raw:
            return response
        try:
            token = RefreshToken(raw)
            if str(token["sub"]) != str(request.user.id):
                return Response(status=status.HTTP_403_FORBIDDEN)
            token.blacklist()
        except TokenError:
            pass  # already invalid or blacklisted: logout is idempotent
        return response


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_object(self) -> User:
        return self.request.user


class ChangePasswordView(APIView):
    throttle_scope = "password"

    @extend_schema(request=ChangePasswordSerializer, responses={204: None})
    @transaction.atomic
    def post(self, request) -> Response:
        serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user: User = request.user
        user.set_password(serializer.validated_data["new_password"])
        user.save(update_fields=["password", "updated_at"])

        # Revoke every refresh token so other sessions must re-authenticate.
        revoke_sessions(user)
        publish_event("user.password_changed", user_id=str(user.id), payload={"email": user.email})

        # The browser that changed the password keeps a fresh session.
        response = Response(status=status.HTTP_204_NO_CONTENT)
        client = session.client_from_request(request)
        if client is not None:
            remember = session.wants_remember(request)
            refresh = issue_refresh(user, remember=remember)
            session.set_refresh_cookie(response, client, str(refresh), remember=remember)
        return response


class PasswordResetRequestView(APIView):
    """Sends a one-hour reset link by email. Always answers 204, so it cannot be used to
    find out which addresses have an account."""

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []
    throttle_scope = "password"

    @extend_schema(request=PasswordResetRequestSerializer, responses={204: None})
    def post(self, request) -> Response:
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()
        user = User.objects.filter(email=email, is_active=True).first()
        if user is not None:
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            publish_event(
                "user.password_reset_requested",
                user_id=str(user.id),
                payload={
                    "reset_url": f"{settings.PASSWORD_RESET_URL}?uid={uid}&token={token}",
                    "valid_minutes": settings.PASSWORD_RESET_TIMEOUT // 60,
                },
            )
            logger.info("password reset requested", extra={"user_id": str(user.id)})
        return Response(status=status.HTTP_204_NO_CONTENT)


class PasswordResetConfirmView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []
    throttle_scope = "password"

    @extend_schema(request=PasswordResetConfirmSerializer, responses={204: None})
    @transaction.atomic
    def post(self, request) -> Response:
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user: User = serializer.validated_data["user"]
        user.set_password(serializer.validated_data["new_password"])  # also voids the link
        # the link came by e-mail, so opening it proves the address is the customer's
        user.email_verified = True
        user.save(update_fields=["password", "email_verified", "updated_at"])
        revoke_sessions(user)
        publish_event("user.password_changed", user_id=str(user.id), payload={"email": user.email})
        logger.info("password reset", extra={"user_id": str(user.id)})
        return Response(status=status.HTTP_204_NO_CONTENT)


class InternalUserContactView(generics.RetrieveAPIView):
    """``GET /internal/v1/users/<id>/contact`` - used by notification-service."""

    queryset = User.objects.all()
    serializer_class = UserContactSerializer
    authentication_classes: list = []
    permission_classes = [IsInternalService]
    lookup_field = "id"


class InternalStatsView(APIView):
    """``GET /internal/v1/stats?since=<iso>&until=<iso>`` - customer sign-ups in a
    window (the daily business summary)."""

    authentication_classes: list = []
    permission_classes = [IsInternalService]

    @extend_schema(exclude=True)
    def get(self, request) -> Response:
        since = parse_datetime(request.query_params.get("since", ""))
        until = parse_datetime(request.query_params.get("until", ""))
        if since is None or until is None:
            raise ValidationError("since and until must be ISO 8601 date-times.")
        customers = User.objects.filter(role="customer")
        joined = customers.filter(date_joined__gte=since, date_joined__lt=until)
        return Response(
            {
                "registrations": joined.count(),
                "registrations_verified": joined.filter(email_verified=True).count(),
                "customers_total": customers.filter(deleted_at__isnull=True).count(),
            }
        )
