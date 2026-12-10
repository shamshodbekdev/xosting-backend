from django.urls import path
from rest_framework.routers import SimpleRouter

from . import views

app_name = "billing"

router = SimpleRouter(trailing_slash=False)
router.register("plans", views.PlanViewSet, basename="plan")
router.register("manage/plans", views.ManagedPlanViewSet, basename="managed-plan")
router.register("subscriptions", views.SubscriptionViewSet, basename="subscription")
router.register("invoices", views.InvoiceViewSet, basename="invoice")
router.register("deposits", views.DepositViewSet, basename="deposit")
router.register("card-transfers", views.CardTransferViewSet, basename="card-transfer")

urlpatterns = [
    path("wallet", views.WalletView.as_view(), name="wallet"),
    path("wallet/transactions", views.WalletTransactionListView.as_view(), name="wallet-ledger"),
    path("wallets", views.WalletListView.as_view(), name="wallets"),
    path("wallets/<uuid:user_id>/adjust", views.WalletAdjustView.as_view(), name="wallet-adjust"),
    path("manage/settings", views.SettingsView.as_view(), name="settings"),
    *router.urls,
]
