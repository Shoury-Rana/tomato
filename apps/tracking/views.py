"""Rider location ingestion and async SSE live tracking views."""

import asyncio

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connections
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError

from apps.accounts.models import Rider, UserRole
from apps.common.exceptions import error_response
from apps.orders.models import Order, OrderStatus
from apps.tracking.eta import compute_order_eta
from apps.tracking.geo import get_rider_location, update_rider_location
from apps.tracking.hub import event_hub, format_sse
from apps.tracking.serializers import RiderLocationPingSerializer

ACTIVE_TRACKED_STATUSES = [
    OrderStatus.ACCEPTED,
    OrderStatus.READY,
    OrderStatus.PICKED_UP,
]


def _cleanup_db_connections() -> None:
    """Close stale/unusable connections without breaking atomic TestCase transactions."""
    for conn in connections.all(initialized_only=True):
        if not conn.in_atomic_block:
            conn.close_if_unusable_or_obsolete()


class RiderLocationView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Update rider live location (Redis GEO + 60s heartbeat)",
        request=RiderLocationPingSerializer,
        responses={200: dict, 403: dict, 404: dict},
    )
    def post(self, request, rider_id):
        rider = Rider.objects.filter(id=rider_id).first()
        if not rider:
            return error_response(
                code="NOT_FOUND",
                message="Rider not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        if request.user.role != UserRole.ADMIN and rider.user_id != request.user.id:
            return error_response(
                code="FORBIDDEN",
                message="You can only update your own location.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        serializer = RiderLocationPingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        lat = serializer.validated_data["lat"]
        lng = serializer.validated_data["lng"]

        loc = update_rider_location(str(rider.id), lat, lng)

        # Publish location + dynamic ETA updates for active orders assigned to this rider
        active_orders = list(
            Order.objects.select_related("restaurant").filter(
                assigned_rider_id=rider.id,
                status__in=ACTIVE_TRACKED_STATUSES,
            )
        )
        for order in active_orders:
            eta = compute_order_eta(order, loc)
            oid = str(order.id)
            event_hub.publish(
                oid,
                "rider.location",
                {
                    "order_id": oid,
                    "rider_id": str(rider.id),
                    "lat": loc["lat"],
                    "lng": loc["lng"],
                    "updated_at": loc["updated_at"],
                },
            )
            event_hub.publish(
                oid,
                "eta.updated",
                {
                    "order_id": oid,
                    "status": order.status,
                    "eta": eta,
                },
            )

        return Response(
            {
                "rider_id": str(rider.id),
                "lat": loc["lat"],
                "lng": loc["lng"],
                "updated_at": loc["updated_at"],
                "ttl_seconds": settings.RIDER_HEARTBEAT_TTL_SECONDS,
            },
            status=status.HTTP_200_OK,
        )


def _json_error(code: str, message: str, http_status: int) -> JsonResponse:
    return JsonResponse(
        {"error": {"code": code, "message": message, "details": {}}},
        status=http_status,
    )


def _authenticate_bearer_sync(auth_header: str):
    if not auth_header or not auth_header.startswith("Bearer "):
        return None, ("UNAUTHORIZED", "Authorization: Bearer <token> header is required.", 401)
    raw_token = auth_header.split(" ", 1)[1].strip()
    if not raw_token:
        return None, ("UNAUTHORIZED", "Bearer token is empty.", 401)
    jwt_auth = JWTAuthentication()
    try:
        validated = jwt_auth.get_validated_token(raw_token)
        user = jwt_auth.get_user(validated)
        return user, None
    except (InvalidToken, TokenError) as exc:
        return None, ("UNAUTHORIZED", f"Invalid or expired token: {exc}", 401)
    finally:
        _cleanup_db_connections()


def _load_order_and_snapshot_sync(order_id, user):
    try:
        return _load_order_and_snapshot_inner(order_id, user)
    finally:
        _cleanup_db_connections()


def _load_order_and_snapshot_inner(order_id, user):
    order = (
        Order.objects.select_related("customer", "restaurant", "assigned_rider")
        .filter(id=order_id)
        .first()
    )
    if not order:
        return None, ("NOT_FOUND", "Order not found.", 404)

    authorized = False
    if user.role == UserRole.ADMIN:
        authorized = True
    elif user.role == UserRole.CUSTOMER and order.customer.user_id == user.id:
        authorized = True
    elif user.role == UserRole.RESTAURANT and order.restaurant.owner_id == user.id:
        authorized = True
    elif (
        user.role == UserRole.RIDER
        and order.assigned_rider is not None
        and order.assigned_rider.user_id == user.id
    ):
        authorized = True

    if not authorized:
        return None, ("FORBIDDEN", "You are not authorized to track this order.", 403)

    rider_loc = (
        get_rider_location(str(order.assigned_rider_id))
        if order.assigned_rider_id
        else None
    )
    eta = compute_order_eta(order, rider_loc)
    snapshot = {
        "order_id": str(order.id),
        "status": order.status,
        "payment_status": order.payment_status,
        "assigned_rider_id": (
            str(order.assigned_rider_id) if order.assigned_rider_id else None
        ),
        "rider_location": rider_loc,
        "eta": eta,
        "restaurant": {
            "id": str(order.restaurant_id),
            "lat": order.restaurant.lat,
            "lng": order.restaurant.lng,
        },
        "destination": {
            "lat": order.delivery_lat,
            "lng": order.delivery_lng,
        },
    }
    return snapshot, None


@csrf_exempt
async def order_track_sse_view(request, order_id):
    """Async SSE stream for real-time order status, rider location, and ETA.

    Authentication: strictly via `Authorization: Bearer <token>` header.
    """
    if request.method != "GET":
        return _json_error("METHOD_NOT_ALLOWED", "Only GET is allowed.", 405)

    auth_header = request.headers.get("Authorization", "")
    user, auth_err = await sync_to_async(_authenticate_bearer_sync)(auth_header)
    if auth_err:
        return _json_error(*auth_err)

    oid = str(order_id)
    keepalive_seconds = float(settings.SSE_KEEPALIVE_SECONDS)

    # Subscribe before reading the snapshot so no event is missed in between.
    queue = event_hub.subscribe(oid)
    try:
        snapshot, err = await sync_to_async(_load_order_and_snapshot_sync)(
            order_id, user
        )
    except BaseException:
        event_hub.unsubscribe(oid, queue)
        raise
    if err:
        event_hub.unsubscribe(oid, queue)
        return _json_error(*err)

    async def event_stream():
        try:
            yield format_sse("snapshot", snapshot)
            if snapshot["status"] in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}:
                return
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=keepalive_seconds)
                    yield format_sse(msg["event"], msg["data"])
                    if msg["event"] == "order.status" and msg["data"].get("status") in {
                        OrderStatus.DELIVERED,
                        OrderStatus.CANCELLED,
                    }:
                        return
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            return
        finally:
            event_hub.unsubscribe(oid, queue)

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response