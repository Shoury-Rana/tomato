"""Health check endpoint verifying PostgreSQL and Redis reachability."""

from django.db import connection
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.tracking.geo import get_redis_client


class HealthView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(summary="Health check", responses={200: dict, 503: dict})
    def get(self, request):
        db_ok = False
        redis_ok = False
        errors = {}

        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            db_ok = True
        except Exception as exc:
            errors["database"] = str(exc)

        try:
            redis_ok = bool(get_redis_client().ping())
        except Exception as exc:
            errors["redis"] = str(exc)

        healthy = db_ok and redis_ok
        payload = {
            "status": "ok" if healthy else "degraded",
            "database": "ok" if db_ok else "error",
            "redis": "ok" if redis_ok else "error",
        }
        if errors:
            payload["errors"] = errors
        return Response(
            payload,
            status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        )
