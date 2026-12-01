"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.urls import path, include

from contact.public_stats import PublicStatsView
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from config.health import LiveHealthView

# An unknown address or an uncaught exception under /api/ answers JSON, not Django's HTML page (config/errors.py).
handler404 = "config.errors.not_found"
handler500 = "config.errors.server_error"

urlpatterns = [
    path(settings.DJANGO_ADMIN_PATH, admin.site.urls),                # "admin/" unless production moves it (DJANGO_ADMIN_PATH)
    path("api/health/", LiveHealthView.as_view(), name="health-live"),   # public "is it up" check for deploys and monitors
    path("api/auth/", include("accounts.urls")),
    path("api/user/", include("accounts.user_urls")),
    path("api/contact/", include("contact.urls")),
    path("api/reviews/", include("reviews.urls")),
    path("api/camera/", include("camera.urls")),
    path("api/images/", include("uploads.urls")),
    path("api/images/", include("thumbnails.urls")),
    path("api/enhancements/", include("enhancement.urls")),
    path("api/validation/", include("validation.urls")),
    path("api/quality/", include("quality_control.urls")),
    path("api/duplicates/", include("duplicates.urls")),
    path("api/identities/", include("identities.urls")),
    path("api/reports/", include("reports.urls")),
    path("api/downloads/", include("downloads.urls")),
    path("api/notifications/", include("notifications.urls")),
    path("api/albums/", include("albums.urls")),
    path("api/memories/", include("memories.urls")),
    path("api/privacy/", include("privacy.urls")),
    path("api/shares/", include("sharing.urls")),
    path("api/events/", include("events.urls")),
    path("api/system/", include("operations.urls")),
    path("api/search/", include("search.urls")),
    path("api/organizations/", include("organizations.urls")),
    path("api/organizations/", include("moderation.urls")),
    path("api/organizations/", include("privacy.organization_urls")),
    path("api/organizations/", include("downloads.organization_urls")),
    path("api/public/stats/", PublicStatsView.as_view(), name="public-stats"),
]

# The interactive API documentation: on unless production switches it off (API_DOCS_PUBLIC=False), then these addresses answer 404.
if settings.API_DOCS_PUBLIC:
    urlpatterns += [
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
        path("api/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    ]
