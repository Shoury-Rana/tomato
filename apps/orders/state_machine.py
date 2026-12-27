"""Order state machine rules and atomic transition service."""

import logging

from django.db import transaction
from django.utils import timezone
from rest_framework import status as http_status

from apps.accounts.models import Rider, UserRole
from apps.common.exceptions import AppAPIError
from apps.orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
from apps.tracking.eta import compute_order_eta
from apps.tracking.geo import get_rider_location
from apps.tracking.hub import event_hub

logger = logging.getLogger(__name__)

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

ALLOWED_ROLES: dict[tuple[str, str], set[str]] = {
    (OrderStatus.PLACED, OrderStatus.ACCEPTED): {UserRole.RESTAURANT, UserRole.ADMIN},
    (OrderStatus.ACCEPTED, OrderStatus.READY): {UserRole.RESTAURANT, UserRole.ADMIN},
    (OrderStatus.READY, OrderStatus.PICKED_UP): {UserRole.RIDER, UserRole.ADMIN},
    (OrderStatus.PICKED_UP, OrderStatus.DELIVERED): {UserRole.RIDER, UserRole.ADMIN},
    (OrderStatus.PLACED, OrderStatus.CANCELLED): {
        UserRole.CUSTOMER,
        UserRole.RESTAURANT,
        UserRole.ADMIN,
    },
    (OrderStatus.ACCEPTED, OrderStatus.CANCELLED): {
        UserRole.CUSTOMER,
        UserRole.RESTAURANT,
        UserRole.ADMIN,
    },
    (OrderStatus.READY, OrderStatus.CANCELLED): {UserRole.RESTAURANT, UserRole.ADMIN},
}


def validate_actor_for_order_transition(order: Order, user, new_status: str) -> None:
    role = user.role
    allowed = ALLOWED_ROLES.get((order.status, new_status), set())
    if role not in allowed:
        raise AppAPIError(
            f"Role {role} is not permitted to transition order from {order.status} to {new_status}.",
            code="FORBIDDEN_TRANSITION",
            http_status=http_status.HTTP_403_FORBIDDEN,
        )

    if role == UserRole.CUSTOMER and order.customer.user_id != user.id:
        raise AppAPIError(
            "You can only modify your own orders.",
            code="FORBIDDEN",
            http_status=http_status.HTTP_403_FORBIDDEN,
        )
    if role == UserRole.RESTAURANT and order.restaurant.owner_id != user.id:
        raise AppAPIError(
            "You can only modify orders for your restaurant.",
            code="FORBIDDEN",
            http_status=http_status.HTTP_403_FORBIDDEN,
        )
    if role == UserRole.RIDER:
        if order.assigned_rider is None or order.assigned_rider.user_id != user.id:
            raise AppAPIError(
                "Only the assigned rider can update this order status.",
                code="FORBIDDEN",
                http_status=http_status.HTTP_403_FORBIDDEN,
            )


def _publish_status_event(order_id: str) -> None:
    try:
        order = (
            Order.objects.select_related("restaurant", "assigned_rider")
            .filter(id=order_id)
            .first()
        )
        if not order:
            return
        rider_loc = (
            get_rider_location(str(order.assigned_rider_id))
            if order.assigned_rider_id
            else None
        )
        eta = compute_order_eta(order, rider_loc)
        event_hub.publish(
            order_id,
            "order.status",
            {
                "order_id": str(order.id),
                "status": order.status,
                "payment_status": order.payment_status,
                "assigned_rider_id": (
                    str(order.assigned_rider_id) if order.assigned_rider_id else None
                ),
                "rider_location": rider_loc,
                "eta": eta,
            },
        )
    except Exception:
        logger.exception("Failed to publish status event for order %s", order_id)


def transition_order_status(
    order_id,
    new_status: str,
    actor_user=None,
    *,
    system_source: str | None = None,
    metadata: dict | None = None,
) -> Order:
    """Atomically validate and apply an order status transition.

    Enforces:
    - Legal state transitions
    - Actor role & ownership (unless system_source is given, e.g. payment webhook)
    - Payment must have succeeded before PLACED -> ACCEPTED
    - Enqueues DispatchJob(DISPATCH_ORDER) in the same DB tx on -> READY
    - Cancels open offers and decrements rider active_orders_count on DELIVERED/CANCELLED
    """
    from apps.dispatch.models import DispatchJob, JobStatus, JobType, OfferStatus
    from apps.dispatch.worker import notify_worker

    if new_status not in OrderStatus.values:
        raise AppAPIError(
            f"Unknown order status: {new_status!r}.",
            code="INVALID_STATUS",
            http_status=http_status.HTTP_400_BAD_REQUEST,
        )

    now = timezone.now()
    should_notify_worker = False

    with transaction.atomic():
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related("customer", "restaurant", "assigned_rider")
            .filter(id=order_id)
            .first()
        )
        if not order:
            raise AppAPIError(
                "Order not found.",
                code="NOT_FOUND",
                http_status=http_status.HTTP_404_NOT_FOUND,
            )

        from_status = order.status
        allowed_next = ALLOWED_TRANSITIONS.get(from_status, set())
        if new_status not in allowed_next:
            raise AppAPIError(
                f"Cannot transition order from {from_status} to {new_status}.",
                code="INVALID_TRANSITION",
                http_status=http_status.HTTP_409_CONFLICT,
                details={"from_status": from_status, "to_status": new_status},
            )

        if system_source is None:
            if actor_user is None:
                raise AppAPIError(
                    "Authentication required.",
                    code="UNAUTHORIZED",
                    http_status=http_status.HTTP_401_UNAUTHORIZED,
                )
            validate_actor_for_order_transition(order, actor_user, new_status)

        if (
            from_status == OrderStatus.PLACED
            and new_status == OrderStatus.ACCEPTED
            and order.payment_status != PaymentStatus.SUCCEEDED
        ):
            raise AppAPIError(
                "Order cannot be accepted before payment succeeds.",
                code="PAYMENT_REQUIRED",
                http_status=http_status.HTTP_409_CONFLICT,
            )

        order.status = new_status
        update_fields = ["status", "updated_at"]

        if new_status == OrderStatus.ACCEPTED:
            order.accepted_at = now
            update_fields.append("accepted_at")
        elif new_status == OrderStatus.READY:
            order.ready_at = now
            update_fields.append("ready_at")
        elif new_status == OrderStatus.PICKED_UP:
            order.picked_up_at = now
            update_fields.append("picked_up_at")
        elif new_status == OrderStatus.DELIVERED:
            order.delivered_at = now
            update_fields.append("delivered_at")
        elif new_status == OrderStatus.CANCELLED:
            order.cancelled_at = now
            update_fields.append("cancelled_at")

        order.save(update_fields=update_fields)

        OrderEvent.objects.create(
            order=order,
            from_status=from_status,
            to_status=new_status,
            actor_id=str(actor_user.id) if actor_user else (system_source or "system"),
            actor_role=actor_user.role if actor_user else "SYSTEM",
            metadata=metadata or {},
        )

        # Enqueue async dispatch strictly inside the same DB transaction
        if new_status == OrderStatus.READY and order.assigned_rider_id is None:
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now,
            )
            should_notify_worker = True

        # Free rider capacity and cancel pending offers (releasing reservations) when terminal
        if new_status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}:
            from apps.dispatch.services import release_pending_offers_for_order

            release_pending_offers_for_order(
                order, new_status=OfferStatus.CANCELLED, now=now
            )
            DispatchJob.objects.filter(order=order, status=JobStatus.PENDING).update(
                status=JobStatus.DONE
            )
            if order.assigned_rider_id is not None:
                rider = Rider.objects.select_for_update().get(
                    id=order.assigned_rider_id
                )
                if rider.active_orders_count > 0:
                    rider.active_orders_count -= 1
                    rider.save(update_fields=["active_orders_count"])

        oid = str(order.id)
        if should_notify_worker:
            transaction.on_commit(notify_worker)
        transaction.on_commit(lambda: _publish_status_event(oid))

    return order