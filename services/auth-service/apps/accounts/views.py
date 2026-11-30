import logging

from django.contrib.auth.models import update_last_login
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import generics, permissions, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.core.events import publish_event
from apps.core.permissions import IsInternalService

from . import session
from .models import User
from .serializers import (
    BrowserLoginSerializer,
    ChangePasswordSerializer,
    LogoutSerializer,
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
        publish_event(
            "user.registered",
            user_id=str(user.id),
            payload={"email": user.email, "first_name": user.first_name},
        )
        logger.info("user registered", extra={"user_id": str(user.id)})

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
            return super().post(request, *args, **kwargs)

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


class InternalUserContactView(generics.RetrieveAPIView):
    """``GET /internal/v1/users/<id>/contact`` - used by notification-service."""

    queryset = User.objects.all()
    serializer_class = UserContactSerializer
    authentication_classes: list = []
    permission_classes = [IsInternalService]
    lookup_field = "id"
