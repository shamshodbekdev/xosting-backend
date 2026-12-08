from django.urls import path
from rest_framework.routers import SimpleRouter
from rest_framework_simplejwt.views import TokenVerifyView

from . import staff, views

app_name = "accounts"

router = SimpleRouter(trailing_slash=False)
router.register("users", staff.ManagedUserViewSet, basename="user")

urlpatterns = [
    path("register", views.RegisterView.as_view(), name="register"),
    path("token", views.LoginView.as_view(), name="token"),
    path("token/refresh", views.RefreshView.as_view(), name="token-refresh"),
    path("token/verify", TokenVerifyView.as_view(), name="token-verify"),
    path("logout", views.LogoutView.as_view(), name="logout"),
    path("me", views.MeView.as_view(), name="me"),
    path("email/code", views.EmailCodeSendView.as_view(), name="email-code"),
    path("email/verify", views.EmailVerifyView.as_view(), name="email-verify"),
    path("password/change", views.ChangePasswordView.as_view(), name="password-change"),
    path("password/reset", views.PasswordResetRequestView.as_view(), name="password-reset"),
    path(
        "password/reset/confirm",
        views.PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
] + router.urls
