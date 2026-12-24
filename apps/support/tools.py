"""Read-only order/ETA/delay tools strictly grounded in PostgreSQL & Redis."""

from django.utils import timezone

from apps.dispatch.models import DispatchOffer, OfferStatus
from apps.orders.models import Order, OrderEvent, OrderStatus
from apps.tracking.eta import compute_order_eta
from apps.tracking.geo import get_rider_location


def get_order_status(order: Order) -> dict:
    return {
        "order_id": str(order.id),
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "assigned_rider_id": (
            str(order.assigned_rider_id) if order.assigned_rider_id else None
        ),
        "created_at": order.created_at.isoformat(),
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
    }


def get_order_timeline(order: Order) -> dict:
    events = OrderEvent.objects.filter(order=order).order_by("created_at")
    return {
        "order_id": str(order.id),
        "events": [
            {
                "from_status": e.from_status,
                "to_status": e.to_status,
                "actor_role": e.actor_role,
                "timestamp": e.created_at.isoformat(),
                "metadata": e.metadata,
            }
            for e in events
        ],
    }


def get_rider_eta(order: Order) -> dict:
    rider_loc = (
        get_rider_location(str(order.assigned_rider_id))
        if order.assigned_rider_id
        else None
    )
    eta = compute_order_eta(order, rider_loc)
    return {
        "order_id": str(order.id),
        "rider_online": rider_loc is not None,
        "rider_location": rider_loc,
        "eta": eta,
    }


def classify_delay_reason(order: Order) -> dict:
    """Deterministic ops delay classifier based on real order/offer timestamps."""
    now = timezone.now()
    rider_loc = (
        get_rider_location(str(order.assigned_rider_id))
        if order.assigned_rider_id
        else None
    )
    eta = compute_order_eta(order, rider_loc)

    if order.status == OrderStatus.CANCELLED:
        return {
            "reason_code": "CANCELLED",
            "severity": "info",
            "explanation": "The order has been cancelled.",
        }

    if order.status == OrderStatus.DELIVERED:
        return {
            "reason_code": "DELIVERED",
            "severity": "info",
            "explanation": "The order has already been delivered.",
        }

    if order.status == OrderStatus.PLACED:
        wait_min = (now - order.created_at).total_seconds() / 60.0
        if order.payment_status != "SUCCEEDED":
            return {
                "reason_code": "PAYMENT_PENDING",
                "severity": "warning" if wait_min > 5 else "info",
                "explanation": (
                    f"Order is awaiting payment confirmation (status={order.payment_status}, "
                    f"waiting {wait_min:.1f} min)."
                ),
            }

    if order.status == OrderStatus.ACCEPTED:
        since_accept = order.accepted_at or order.created_at
        elapsed_min = (now - since_accept).total_seconds() / 60.0
        prep_target = float(order.restaurant.avg_prep_minutes)
        if elapsed_min > prep_target + 5:
            return {
                "reason_code": "RESTAURANT_PREP_DELAY",
                "severity": "high",
                "explanation": (
                    f"Restaurant preparation is taking longer than expected "
                    f"({elapsed_min:.1f} min elapsed vs {prep_target:.0f} min typical prep time)."
                ),
            }
        return {
            "reason_code": "ON_TIME",
            "severity": "info",
            "explanation": (
                f"Restaurant is preparing the order ({elapsed_min:.1f} min elapsed, "
                f"typical prep time {prep_target:.0f} min)."
            ),
        }

    if order.status == OrderStatus.READY and order.assigned_rider_id is None:
        expired_count = DispatchOffer.objects.filter(
            order=order, status=OfferStatus.EXPIRED
        ).count()
        pending_count = DispatchOffer.objects.filter(
            order=order, status=OfferStatus.PENDING, expires_at__gt=now
        ).count()
        if expired_count > 0:
            return {
                "reason_code": "OFFER_TIMEOUT_REASSIGN",
                "severity": "high",
                "explanation": (
                    f"Previous rider offer(s) timed out ({expired_count} expired); "
                    "the dispatcher is reassigning to the next nearest rider."
                ),
            }
        if pending_count > 0:
            return {
                "reason_code": "WAITING_FOR_RIDER_ACCEPTANCE",
                "severity": "medium",
                "explanation": "Order is ready and awaiting acceptance from a nearby rider.",
            }
        return {
            "reason_code": "WAITING_FOR_RIDER",
            "severity": "high",
            "explanation": "Order is ready, but no available nearby rider has been assigned yet.",
        }

    if order.status == OrderStatus.READY and order.assigned_rider_id is not None:
        wait_min = (now - (order.ready_at or order.created_at)).total_seconds() / 60.0
        if wait_min > 10:
            return {
                "reason_code": "RIDER_PICKUP_DELAY",
                "severity": "medium",
                "explanation": (
                    f"Rider is assigned and heading to the restaurant "
                    f"(ready for {wait_min:.1f} min)."
                ),
            }
        return {
            "reason_code": "ON_TIME",
            "severity": "info",
            "explanation": "Rider is assigned and on the way to pick up the order.",
        }

    if order.status == OrderStatus.PICKED_UP:
        if rider_loc is None:
            return {
                "reason_code": "RIDER_OFFLINE",
                "severity": "high",
                "explanation": "Order is picked up, but the rider has not sent a live location ping in the last 60 seconds.",
            }
        if eta["distance_km"] > 5.0:
            return {
                "reason_code": "LONG_ROUTE",
                "severity": "medium",
                "explanation": (
                    f"Rider is en route with {eta['distance_km']} km remaining "
                    f"(estimated {eta['eta_minutes']} min)."
                ),
            }
        return {
            "reason_code": "ON_TIME",
            "severity": "info",
            "explanation": (
                f"Rider is en route to your destination ({eta['distance_km']} km away, "
                f"ETA ~{eta['eta_minutes']} min)."
            ),
        }

    return {
        "reason_code": "ON_TIME",
        "severity": "info",
        "explanation": f"Order is currently {order.status}.",
    }


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "get_order_status",
            "description": "Fetch the exact current status, payment status, assigned rider, and timestamps for the order.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_timeline",
            "description": "Fetch the chronological history of order state transitions.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_eta",
            "description": "Fetch the assigned rider's live location status and calculated ETA.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_delay_reason",
            "description": "Classify the current delay reason code and explanation for operations.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
]


def execute_tool(name: str, order: Order) -> dict:
    if name == "get_order_status":
        return get_order_status(order)
    if name == "get_order_timeline":
        return get_order_timeline(order)
    if name == "get_rider_eta":
        return get_rider_eta(order)
    if name == "classify_delay_reason":
        return classify_delay_reason(order)
    return {"error": f"Unknown tool: {name}"}
