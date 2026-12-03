from django.urls import path

from . import views

app_name = "analytics"

urlpatterns = [
    path("collect", views.CollectView.as_view(), name="collect"),
    path("summary", views.SummaryView.as_view(), name="summary"),
]
