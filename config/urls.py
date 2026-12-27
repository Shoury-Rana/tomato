"""Root URL configuration for Tomato Live."""

from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.views.defaults import page_not_found, server_error
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.common.views import HealthView


def api_not_found_view(request, exception=None):
    """Return the uniform JSON error envelope for unknown /api/* routes."""
    if request.path.startswith("/api/"):
        return JsonResponse(
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": "Endpoint or resource not found.",
                    "details": {},
                }
            },
            status=404,
        )
    return page_not_found(request, exception)


def api_server_error_view(request):
    """Return the uniform JSON error envelope for unhandled /api/* errors."""
    if request.path.startswith("/api/"):
        return JsonResponse(
            {
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected server error occurred.",
                    "details": {},
                }
            },
            status=500,
        )
    return server_error(request)


handler404 = "config.urls.api_not_found_view"
handler500 = "config.urls.api_server_error_view"

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health", HealthView.as_view(), name="health"),
    path("api/schema", SpectacularAPIView.as_view(), name="schema"),
    path(
        "docs",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path("api/", include("apps.accounts.urls")),
    path("api/", include("apps.orders.urls")),
    path("api/", include("apps.tracking.urls")),
    path("api/", include("apps.dispatch.urls")),
    path("api/", include("apps.payments.urls")),
    path("api/", include("apps.support.urls")),
]