"""Concurrency-safe dispatch, offer expiration, and acceptance services."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status as http_status

from apps.accounts.models import Rider
from apps.common.exceptions import AppAPIError
from apps.dispatch.models import (
    DispatchJob,
    DispatchOffer,
    JobStatus,
    JobType,
    OfferStatus,
)
from apps.orders.models import Order, OrderEvent, OrderStatus
from apps.tracking.eta import compute_order_eta
from apps.tracking.geo import find_nearest_online_riders, get_rider_location
from apps.tracking.hub import event_hub

logger = logging.getLogger(__name__)


def _publish_assignment_event(order_id: str, rider_id: str) -> None:
    try:
        order = Order.objects.select_related("restaurant").filter(id=order_id).first()
        if not order:
            return
        rider_loc = get_rider_location(rider_id)
        eta = compute_order_eta(order, rider_loc)
        event_hub.publish(
            order_id,
            "order.status",
            {
                "order_id": order_id,
                "status": order.status,
                "assigned_rider_id": rider_id,
                "rider_location": rider_loc,
                "eta": eta,
            },
        )
    except Exception:
        logger.exception("Failed to publish assignment event for order %s", order_id)


def create_next_offer_for_order(order_id) -> DispatchOffer | None:
    """Find nearest online rider with spare capacity and issue a 30s DispatchOffer.

    Re-schedules a DISPATCH_ORDER job with backoff if no rider is available yet.
    """
    now = timezone.now()
    offer_ttl = timedelta(seconds=int(settings.DISPATCH_OFFER_TTL_SECONDS))
    backoff = timedelta(seconds=int(settings.DISPATCH_RETRY_BACKOFF_SECONDS))

    with transaction.atomic():
        order = (
            Order.objects.select_for_update()
            .select_related("restaurant")
            .filter(id=order_id)
            .first()
        )
        if not order:
            return None
        if order.status != OrderStatus.READY or order.assigned_rider_id is not None:
            return None

        # Lazily expire any stale PENDING offer for this order
        expired_qs = DispatchOffer.objects.filter(
            order=order, status=OfferStatus.PENDING, expires_at__lte=now
        )
        if expired_qs.exists():
            expired_qs.update(status=OfferStatus.EXPIRED, responded_at=now)

        # If there is already a live PENDING offer, do not double-offer
        if DispatchOffer.objects.filter(
            order=order, status=OfferStatus.PENDING, expires_at__gt=now
        ).exists():
            return None

        already_offered_ids = set(
            str(rid)
            for rid in DispatchOffer.objects.filter(order=order).values_list(
                "rider_id", flat=True
            )
        )

        # Query Redis GEO across expanding radius steps (outside heavy locks where possible;
        # Redis GEO read is sub-millisecond).
        chosen_rider = None
        chosen_distance = 0.0
        for radius_km in settings.DISPATCH_RADIUS_STEPS_KM:
            candidates = find_nearest_online_riders(
                lat=order.restaurant.lat,
                lng=order.restaurant.lng,
                radius_km=radius_km,
                limit=25,
                exclude_ids=already_offered_ids,
            )
            if not candidates:
                continue

            dist_by_id = {c["rider_id"]: c["distance_km"] for c in candidates}
            candidate_ids = [c["rider_id"] for c in candidates]

            available_riders = {
                str(r.id): r
                for r in Rider.objects.select_for_update(skip_locked=True).filter(
                    id__in=candidate_ids,
                    active_orders_count__lt=F("capacity"),
                )
            }
            for rid in candidate_ids:
                if rid in available_riders:
                    chosen_rider = available_riders[rid]
                    chosen_distance = dist_by_id[rid]
                    break
            if chosen_rider is not None:
                break

        if chosen_rider is None:
            # Schedule a retry so the order is picked up as soon as a rider is free
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now + backoff,
            )
            return None

        expires_at = now + offer_ttl
        try:
            offer = DispatchOffer.objects.create(
                order=order,
                rider=chosen_rider,
                status=OfferStatus.PENDING,
                distance_km=chosen_distance,
                expires_at=expires_at,
            )
        except IntegrityError:
            # Another concurrent worker already offered this rider; retry immediately
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now + timedelta(seconds=1),
            )
            return None

        DispatchJob.objects.create(
            order=order,
            offer=offer,
            job_type=JobType.EXPIRE_OFFER,
            run_at=expires_at,
        )
        return offer


def expire_offer(offer_id) -> bool:
    """Expire a PENDING offer if past expires_at and trigger reassignment."""
    now = timezone.now()
    with transaction.atomic():
        offer = (
            DispatchOffer.objects.select_for_update()
            .select_related("order")
            .filter(id=offer_id)
            .first()
        )
        if not offer or offer.status != OfferStatus.PENDING:
            return False
        if offer.expires_at > now:
            # Too early; reschedule
            DispatchJob.objects.create(
                order=offer.order,
                offer=offer,
                job_type=JobType.EXPIRE_OFFER,
                run_at=offer.expires_at,
            )
            return False

        offer.status = OfferStatus.EXPIRED
        offer.responded_at = now
        offer.save(update_fields=["status", "responded_at"])

        order = Order.objects.select_for_update().get(id=offer.order_id)
        if order.status == OrderStatus.READY and order.assigned_rider_id is None:
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now,
            )
        return True


def accept_offer(rider_id, offer_id, actor_user=None) -> tuple[DispatchOffer, Order]:
    """Concurrency-safe offer acceptance.

    Strict global lock order to prevent deadlocks:
        1. Order (select_for_update)
        2. Rider (select_for_update)
        3. DispatchOffer (select_for_update)
    """
    now = timezone.now()

    # Read offer's order_id unlocked first so we can acquire locks in canonical order
    offer_ref = (
        DispatchOffer.objects.filter(id=offer_id)
        .values("id", "order_id", "rider_id")
        .first()
    )
    if not offer_ref:
        raise AppAPIError(
            "Offer not found.",
            code="OFFER_NOT_FOUND",
            http_status=http_status.HTTP_404_NOT_FOUND,
        )
    if str(offer_ref["rider_id"]) != str(rider_id):
        raise AppAPIError(
            "Offer does not belong to this rider.",
            code="FORBIDDEN",
            http_status=http_status.HTTP_403_FORBIDDEN,
        )

    try:
        with transaction.atomic():
            order = (
                Order.objects.select_for_update()
                .filter(id=offer_ref["order_id"])
                .first()
            )
            if not order:
                raise AppAPIError(
                    "Order not found.",
                    code="NOT_FOUND",
                    http_status=http_status.HTTP_404_NOT_FOUND,
                )

            rider = Rider.objects.select_for_update().filter(id=rider_id).first()
            if not rider:
                raise AppAPIError(
                    "Rider not found.",
                    code="NOT_FOUND",
                    http_status=http_status.HTTP_404_NOT_FOUND,
                )

            offer = (
                DispatchOffer.objects.select_for_update()
                .filter(id=offer_id)
                .first()
            )
            if not offer or str(offer.rider_id) != str(rider.id):
                raise AppAPIError(
                    "Offer not found.",
                    code="OFFER_NOT_FOUND",
                    http_status=http_status.HTTP_404_NOT_FOUND,
                )

            if offer.status != OfferStatus.PENDING:
                raise AppAPIError(
                    f"Offer is no longer pending (status={offer.status}).",
                    code="OFFER_NOT_PENDING",
                    http_status=http_status.HTTP_409_CONFLICT,
                )

            if offer.expires_at <= now:
                offer.status = OfferStatus.EXPIRED
                offer.responded_at = now
                offer.save(update_fields=["status", "responded_at"])
                if (
                    order.status == OrderStatus.READY
                    and order.assigned_rider_id is None
                ):
                    DispatchJob.objects.create(
                        order=order,
                        job_type=JobType.DISPATCH_ORDER,
                        run_at=now,
                    )
                raise AppAPIError(
                    "Offer has expired.",
                    code="OFFER_EXPIRED",
                    http_status=http_status.HTTP_409_CONFLICT,
                )

            if order.status != OrderStatus.READY:
                raise AppAPIError(
                    f"Order is not ready for assignment (status={order.status}).",
                    code="ORDER_NOT_READY",
                    http_status=http_status.HTTP_409_CONFLICT,
                )

            if order.assigned_rider_id is not None:
                offer.status = OfferStatus.CANCELLED
                offer.responded_at = now
                offer.save(update_fields=["status", "responded_at"])
                raise AppAPIError(
                    "Order has already been assigned to another rider.",
                    code="ORDER_ALREADY_ASSIGNED",
                    http_status=http_status.HTTP_409_CONFLICT,
                )

            if rider.active_orders_count >= rider.capacity:
                raise AppAPIError(
                    "Rider is already at full capacity.",
                    code="RIDER_AT_CAPACITY",
                    http_status=http_status.HTTP_409_CONFLICT,
                )

            # Commit assignment atomically
            offer.status = OfferStatus.ACCEPTED
            offer.responded_at = now
            offer.save(update_fields=["status", "responded_at"])

            order.assigned_rider = rider
            order.save(update_fields=["assigned_rider", "updated_at"])

            rider.active_orders_count += 1
            rider.save(update_fields=["active_orders_count"])

            # Cancel any other open offers & jobs for this order
            DispatchOffer.objects.filter(
                order=order, status=OfferStatus.PENDING
            ).exclude(id=offer.id).update(
                status=OfferStatus.CANCELLED, responded_at=now
            )
            DispatchJob.objects.filter(
                order=order, status=JobStatus.PENDING
            ).update(status=JobStatus.DONE)

            OrderEvent.objects.create(
                order=order,
                from_status=order.status,
                to_status=order.status,
                actor_id=str(actor_user.id) if actor_user else str(rider.user_id),
                actor_role=actor_user.role if actor_user else "RIDER",
                metadata={"event": "rider_assigned", "rider_id": str(rider.id)},
            )

            oid = str(order.id)
            rid = str(rider.id)
            transaction.on_commit(lambda: _publish_assignment_event(oid, rid))

    except IntegrityError as exc:
        raise AppAPIError(
            "Concurrent assignment conflict; order or rider capacity already claimed.",
            code="ASSIGNMENT_CONFLICT",
            http_status=http_status.HTTP_409_CONFLICT,
        ) from exc

    return offer, order
