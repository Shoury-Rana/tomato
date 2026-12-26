"""Order creation (idempotent), retrieval, and state transition views."""

import hashlib
import json

from django.db import IntegrityError, transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Customer, Restaurant, UserRole
from apps.common.exceptions import AppAPIError, error_response
from apps.orders.models import Order, OrderEvent, OrderStatus
from apps.orders.serializers import (
    CreateOrderSerializer,
    OrderSerializer,
    OrderStatusTransitionSerializer,
)
from apps.orders.state_machine import transition_order_status


def _compute_request_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _can_view_order(user, order: Order) -> bool:
    if user.role == UserRole.ADMIN:
        return True
    if user.role == UserRole.CUSTOMER and order.customer.user_id == user.id:
        return True
    if user.role == UserRole.RESTAURANT and order.restaurant.owner_id == user.id:
        return True
    if (
        user.role == UserRole.RIDER
        and order.assigned_rider is not None
        and order.assigned_rider.user_id == user.id
    ):
        return True
    return False


class OrderListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Create order (idempotent)",
        parameters=[
            OpenApiParameter(
                name="Idempotency-Key",
                required=True,
                location=OpenApiParameter.HEADER,
                type=str,
            )
        ],
        request=CreateOrderSerializer,
        responses={200: OrderSerializer, 201: OrderSerializer, 400: dict, 409: dict},
    )
    def post(self, request):
        if request.user.role != UserRole.CUSTOMER:
            return error_response(
                code="FORBIDDEN",
                message="Only customers can place orders.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        idempotency_key = request.headers.get("Idempotency-Key", "").strip()
        if not idempotency_key:
            return error_response(
                code="MISSING_IDEMPOTENCY_KEY",
                message="Idempotency-Key header is required.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )
        if len(idempotency_key) > 255:
            return error_response(
                code="VALIDATION_ERROR",
                message="Idempotency-Key header must be at most 255 characters.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CreateOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        customer = Customer.objects.filter(user=request.user).first()
        if not customer:
            return error_response(
                code="PROFILE_NOT_FOUND",
                message="Customer profile not found for user.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        request_hash = _compute_request_hash(
            {
                "restaurant_id": str(data["restaurant_id"]),
                "items": data["items"],
                "total": str(data["total"]),
                "delivery_lat": data["delivery_lat"],
                "delivery_lng": data["delivery_lng"],
            }
        )

        # Fast-path idempotency check
        existing = Order.objects.filter(
            customer=customer, idempotency_key=idempotency_key
        ).first()
        if existing:
            if existing.request_hash != request_hash:
                return error_response(
                    code="IDEMPOTENCY_KEY_REUSED",
                    message="Idempotency-Key was already used with a different request payload.",
                    http_status=status.HTTP_409_CONFLICT,
                )
            return Response(OrderSerializer(existing).data, status=status.HTTP_200_OK)

        restaurant = Restaurant.objects.filter(id=data["restaurant_id"]).first()
        if not restaurant:
            return error_response(
                code="RESTAURANT_NOT_FOUND",
                message="Restaurant not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        serializable_items = [
            {
                "name": item["name"],
                "qty": item["qty"],
                "price": str(item["price"]),
            }
            for item in data["items"]
        ]

        try:
            with transaction.atomic():
                order = Order.objects.create(
                    customer=customer,
                    restaurant=restaurant,
                    status=OrderStatus.PLACED,
                    total=data["total"],
                    items=serializable_items,
                    delivery_lat=data["delivery_lat"],
                    delivery_lng=data["delivery_lng"],
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                )
                OrderEvent.objects.create(
                    order=order,
                    from_status="",
                    to_status=OrderStatus.PLACED,
                    actor_id=str(request.user.id),
                    actor_role=request.user.role,
                    metadata={"total": str(order.total)},
                )
        except IntegrityError:
            existing = Order.objects.filter(
                customer=customer, idempotency_key=idempotency_key
            ).first()
            if existing is None:
                raise
            if existing.request_hash != request_hash:
                return error_response(
                    code="IDEMPOTENCY_KEY_REUSED",
                    message="Idempotency-Key was already used with a different request payload.",
                    http_status=status.HTTP_409_CONFLICT,
                )
            return Response(OrderSerializer(existing).data, status=status.HTTP_200_OK)

        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


class OrderDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary="Get order details", responses={200: OrderSerializer, 404: dict})
    def get(self, request, order_id):
        order = (
            Order.objects.select_related("customer", "restaurant", "assigned_rider")
            .filter(id=order_id)
            .first()
        )
        if not order:
            return error_response(
                code="NOT_FOUND",
                message="Order not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if not _can_view_order(request.user, order):
            return error_response(
                code="FORBIDDEN",
                message="You are not authorized to view this order.",
                http_status=status.HTTP_403_FORBIDDEN,
            )
        return Response(OrderSerializer(order).data, status=status.HTTP_200_OK)


class OrderStatusView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Transition order status",
        request=OrderStatusTransitionSerializer,
        responses={200: OrderSerializer, 403: dict, 404: dict, 409: dict},
    )
    def post(self, request, order_id):
        serializer = OrderStatusTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_status = serializer.validated_data["status"]

        try:
            order = transition_order_status(
                order_id=order_id,
                new_status=new_status,
                actor_user=request.user,
            )
        except AppAPIError:
            raise

        return Response(OrderSerializer(order).data, status=status.HTTP_200_OK)