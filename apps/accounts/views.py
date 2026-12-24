"""Auth and evaluation actor seeding views."""

import random
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import Customer, Restaurant, Rider, User, UserRole
from apps.accounts.serializers import (
    EvalActorsRequestSerializer,
    EvalActorsResponseSerializer,
)
from apps.common.exceptions import error_response
from apps.tracking.geo import update_rider_location


def _issue_access_token(user: User) -> str:
    token = AccessToken.for_user(user)
    token["role"] = user.role
    return str(token)


class EvalActorsView(APIView):
    """Seed test riders, restaurants, and customers (flag-gated)."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Seed eval actors (flag-gated)",
        request=EvalActorsRequestSerializer,
        responses={201: EvalActorsResponseSerializer, 403: dict},
    )
    def post(self, request):
        if not settings.ENABLE_EVAL_ENDPOINTS:
            return error_response(
                code="EVAL_DISABLED",
                message="Eval seeding endpoint is disabled.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        serializer = EvalActorsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        base_lat = data["near"]["lat"]
        base_lng = data["near"]["lng"]
        rider_capacity = data["rider_capacity"]
        batch_tag = uuid.uuid4().hex[:8]
        now = timezone.now()

        riders_out = []
        restaurants_out = []
        customers_out = []

        with transaction.atomic():
            for i in range(data["riders"]):
                # Place riders near the target coordinate (~0-500m jitter)
                lat = base_lat + random.uniform(-0.004, 0.004)
                lng = base_lng + random.uniform(-0.004, 0.004)
                user = User.objects.create(
                    username=f"eval_rider_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                    role=UserRole.RIDER,
                )
                user.set_unusable_password()
                user.save(update_fields=["password"])
                rider = Rider.objects.create(
                    user=user,
                    capacity=rider_capacity,
                    active_orders_count=0,
                    last_lat=lat,
                    last_lng=lng,
                    last_seen_at=now,
                )
                riders_out.append(
                    {
                        "id": str(rider.id),
                        "token": _issue_access_token(user),
                        "capacity": rider.capacity,
                        "_lat": lat,
                        "_lng": lng,
                    }
                )

            for i in range(data["restaurants"]):
                lat = base_lat + random.uniform(-0.003, 0.003)
                lng = base_lng + random.uniform(-0.003, 0.003)
                user = User.objects.create(
                    username=f"eval_rest_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                    role=UserRole.RESTAURANT,
                )
                user.set_unusable_password()
                user.save(update_fields=["password"])
                restaurant = Restaurant.objects.create(
                    owner=user,
                    name=f"Eval Restaurant {batch_tag}-{i}",
                    lat=lat,
                    lng=lng,
                )
                restaurants_out.append(
                    {
                        "id": str(restaurant.id),
                        "token": _issue_access_token(user),
                    }
                )

            for i in range(data["customers"]):
                lat = base_lat + random.uniform(-0.005, 0.005)
                lng = base_lng + random.uniform(-0.005, 0.005)
                user = User.objects.create(
                    username=f"eval_cust_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                    role=UserRole.CUSTOMER,
                )
                user.set_unusable_password()
                user.save(update_fields=["password"])
                customer = Customer.objects.create(
                    user=user,
                    default_lat=lat,
                    default_lng=lng,
                )
                customers_out.append(
                    {
                        "id": str(customer.id),
                        "token": _issue_access_token(user),
                    }
                )

        # Register seeded riders in Redis GEO after DB commit
        for r in riders_out:
            lat = r.pop("_lat")
            lng = r.pop("_lng")
            update_rider_location(r["id"], lat, lng)

        return Response(
            {
                "riders": riders_out,
                "restaurants": restaurants_out,
                "customers": customers_out,
            },
            status=status.HTTP_201_CREATED,
        )
