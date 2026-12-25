"""Root URL configuration for KeySpace."""

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("workspaces.urls")),
]
