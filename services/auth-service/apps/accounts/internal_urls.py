from django.urls import path

from . import views

app_name = "internal"

urlpatterns = [
    path("stats", views.InternalStatsView.as_view(), name="stats"),
    path("users/<uuid:id>/contact", views.InternalUserContactView.as_view(), name="user-contact"),
]
