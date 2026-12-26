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
from apps.tracking.geo import update_rider_locations_batch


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

        users_to_create: list[User] = []
        riders_to_create: list[Rider] = []
        restaurants_to_create: list[Restaurant] = []
        customers_to_create: list[Customer] = []
        geo_entries: list[tuple[str, float, float]] = []

        riders_out: list[dict] = []
        restaurants_out: list[dict] = []
        customers_out: list[dict] = []

        for i in range(data["riders"]):
            # Place riders near the target coordinate (~0-500m jitter)
            lat = base_lat + random.uniform(-0.004, 0.004)
            lng = base_lng + random.uniform(-0.004, 0.004)
            user = User(
                username=f"eval_rider_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                role=UserRole.RIDER,
            )
            user.set_unusable_password()
            rider = Rider(
                user=user,
                capacity=rider_capacity,
                active_orders_count=0,
                reserved_orders_count=0,
                last_lat=lat,
                last_lng=lng,
                last_seen_at=now,
            )
            users_to_create.append(user)
            riders_to_create.append(rider)
            geo_entries.append((str(rider.id), lat, lng))
            riders_out.append(
                {
                    "id": str(rider.id),
                    "token": _issue_access_token(user),
                    "capacity": rider.capacity,
                }
            )

        for i in range(data["restaurants"]):
            lat = base_lat + random.uniform(-0.003, 0.003)
            lng = base_lng + random.uniform(-0.003, 0.003)
            user = User(
                username=f"eval_rest_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                role=UserRole.RESTAURANT,
            )
            user.set_unusable_password()
            restaurant = Restaurant(
                owner=user,
                name=f"Eval Restaurant {batch_tag}-{i}",
                lat=lat,
                lng=lng,
            )
            users_to_create.append(user)
            restaurants_to_create.append(restaurant)
            restaurants_out.append(
                {
                    "id": str(restaurant.id),
                    "token": _issue_access_token(user),
                }
            )

        for i in range(data["customers"]):
            lat = base_lat + random.uniform(-0.005, 0.005)
            lng = base_lng + random.uniform(-0.005, 0.005)
            user = User(
                username=f"eval_cust_{batch_tag}_{i}_{uuid.uuid4().hex[:6]}",
                role=UserRole.CUSTOMER,
            )
            user.set_unusable_password()
            customer = Customer(
                user=user,
                default_lat=lat,
                default_lng=lng,
            )
            users_to_create.append(user)
            customers_to_create.append(customer)
            customers_out.append(
                {
                    "id": str(customer.id),
                    "token": _issue_access_token(user),
                }
            )

        with transaction.atomic():
            if users_to_create:
                User.objects.bulk_create(users_to_create)
            if riders_to_create:
                Rider.objects.bulk_create(riders_to_create)
            if restaurants_to_create:
                Restaurant.objects.bulk_create(restaurants_to_create)
            if customers_to_create:
                Customer.objects.bulk_create(customers_to_create)

        # Register seeded riders in Redis GEO in a single pipeline after DB commit
        if geo_entries:
            update_rider_locations_batch(geo_entries)

        return Response(
            {
                "riders": riders_out,
                "restaurants": restaurants_out,
                "customers": customers_out,
            },
            status=status.HTTP_201_CREATED,
        )