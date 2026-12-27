"""Concurrency-safe dispatch, capacity reservations, offer expiration, and acceptance."""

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

MAX_DISPATCH_ATTEMPTS = 10
MAX_DISPATCH_AGE_SECONDS = 600  # 10 minutes after READY
_RETRY_BACKOFF_MULTIPLIERS = (1, 1, 2, 2, 4, 6, 12)


def _compute_retry_delay_seconds(attempt: int, base_seconds: int) -> int:
    base = max(1, int(base_seconds))
    idx = min(max(0, attempt - 1), len(_RETRY_BACKOFF_MULTIPLIERS) - 1)
    cap = max(60, base)
    return min(cap, base * _RETRY_BACKOFF_MULTIPLIERS[idx])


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


def _decrement_reservation(rider: Rider) -> None:
    if rider.reserved_orders_count > 0:
        rider.reserved_orders_count -= 1
        rider.save(update_fields=["reserved_orders_count"])


def release_pending_offers_for_order(
    order: Order,
    *,
    new_status: str = OfferStatus.CANCELLED,
    exclude_offer_id=None,
    only_expired: bool = False,
    now=None,
) -> int:
    """Release pending offers for an already-locked order and decrement rider reservations.

    Caller MUST hold the `Order` row lock (`select_for_update()`).
    Riders are locked in deterministic ascending UUID order to avoid deadlocks.
    """
    current_time = now or timezone.now()
    qs = DispatchOffer.objects.filter(order=order, status=OfferStatus.PENDING)
    if exclude_offer_id is not None:
        qs = qs.exclude(id=exclude_offer_id)
    if only_expired:
        qs = qs.filter(expires_at__lte=current_time)

    pending_refs = list(qs.values("id", "rider_id"))
    if not pending_refs:
        return 0

    offer_ids = [ref["id"] for ref in pending_refs]
    rider_ids = sorted({ref["rider_id"] for ref in pending_refs}, key=str)

    # Lock riders in canonical ID order, then offers
    locked_riders = {
        r.id: r
        for r in Rider.objects.select_for_update().filter(id__in=rider_ids).order_by("id")
    }
    locked_offers = list(
        DispatchOffer.objects.select_for_update().filter(
            id__in=offer_ids, status=OfferStatus.PENDING
        )
    )
    released_count = 0
    for off in locked_offers:
        off.status = new_status
        off.responded_at = current_time
        off.save(update_fields=["status", "responded_at"])
        rider = locked_riders.get(off.rider_id)
        if rider is not None and rider.reserved_orders_count > 0:
            rider.reserved_orders_count -= 1
            rider.save(update_fields=["reserved_orders_count"])
        released_count += 1
    return released_count


def create_next_offer_for_order(order_id) -> DispatchOffer | None:
    """Find nearest online rider with unreserved spare capacity and issue a 30s offer.

    Atomically reserves 1 slot in `rider.reserved_orders_count` inside the same
    DB transaction as `DispatchOffer(status=PENDING)`. DB CHECK constraint
    `active_orders_count + reserved_orders_count <= capacity` guarantees no
    concurrent dispatch workers can over-reserve a rider.
    """
    now = timezone.now()
    offer_ttl = timedelta(seconds=int(settings.DISPATCH_OFFER_TTL_SECONDS))

    with transaction.atomic():
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related("restaurant")
            .filter(id=order_id)
            .first()
        )
        if not order:
            return None
        if order.status != OrderStatus.READY or order.assigned_rider_id is not None:
            return None

        # Lazily expire any stale PENDING offers for this order and release reservations
        release_pending_offers_for_order(
            order, new_status=OfferStatus.EXPIRED, only_expired=True, now=now
        )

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

        chosen_rider = None
        chosen_distance = 0.0
        excluded_ids = set(already_offered_ids)
        for radius_km in settings.DISPATCH_RADIUS_STEPS_KM:
            candidates = find_nearest_online_riders(
                lat=order.restaurant.lat,
                lng=order.restaurant.lng,
                radius_km=radius_km,
                limit=50,
                exclude_ids=excluded_ids,
            )
            if not candidates:
                continue

            dist_by_id = {c["rider_id"]: c["distance_km"] for c in candidates}
            candidate_ids = [c["rider_id"] for c in candidates]

            available_riders = {
                str(r.id): r
                for r in Rider.objects.select_for_update(skip_locked=True).filter(
                    id__in=candidate_ids,
                    active_orders_count__lt=F("capacity") - F("reserved_orders_count"),
                )
            }
            for rid in candidate_ids:
                if rid in available_riders:
                    chosen_rider = available_riders[rid]
                    chosen_distance = dist_by_id[rid]
                    break
            if chosen_rider is not None:
                break
            excluded_ids.update(candidate_ids)

        if chosen_rider is None:
            ready_anchor = order.ready_at or order.created_at
            order_age_seconds = (now - ready_anchor).total_seconds()
            attempt_count = DispatchJob.objects.filter(
                order=order, job_type=JobType.DISPATCH_ORDER
            ).count()
            if (
                attempt_count >= MAX_DISPATCH_ATTEMPTS
                or order_age_seconds >= MAX_DISPATCH_AGE_SECONDS
            ):
                logger.warning(
                    "Stopping dispatch retries for order %s (attempts=%d, age=%.1fs): no available rider.",
                    order.id,
                    attempt_count,
                    order_age_seconds,
                )
                return None

            delay_seconds = _compute_retry_delay_seconds(
                attempt_count, int(settings.DISPATCH_RETRY_BACKOFF_SECONDS)
            )
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now + timedelta(seconds=delay_seconds),
            )
            return None

        expires_at = now + offer_ttl
        try:
            # Use a savepoint so IntegrityError does not abort the outer transaction
            with transaction.atomic():
                # Reserve capacity atomically alongside creating the PENDING offer
                chosen_rider.reserved_orders_count += 1
                chosen_rider.save(update_fields=["reserved_orders_count"])

                offer = DispatchOffer.objects.create(
                    order=order,
                    rider=chosen_rider,
                    status=OfferStatus.PENDING,
                    distance_km=chosen_distance,
                    expires_at=expires_at,
                )
        except IntegrityError:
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
    """Expire a PENDING offer if past expires_at, release reservation, and reassign.

    Follows strict global lock order: Order -> Rider -> DispatchOffer.
    """
    now = timezone.now()
    offer_ref = (
        DispatchOffer.objects.filter(id=offer_id)
        .values("id", "order_id", "rider_id")
        .first()
    )
    if not offer_ref:
        return False

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=offer_ref["order_id"]).first()
        if not order:
            return False
        rider = Rider.objects.select_for_update().filter(id=offer_ref["rider_id"]).first()
        offer = DispatchOffer.objects.select_for_update().filter(id=offer_id).first()

        if not offer or offer.status != OfferStatus.PENDING:
            return False
        if offer.expires_at > now:
            DispatchJob.objects.create(
                order=order,
                offer=offer,
                job_type=JobType.EXPIRE_OFFER,
                run_at=offer.expires_at,
            )
            return False

        offer.status = OfferStatus.EXPIRED
        offer.responded_at = now
        offer.save(update_fields=["status", "responded_at"])
        if rider is not None:
            _decrement_reservation(rider)

        if order.status == OrderStatus.READY and order.assigned_rider_id is None:
            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now,
            )
        return True


def reject_offer(rider_id, offer_id) -> DispatchOffer:
    """Reject a PENDING offer, release reservation, and trigger reassignment.

    Follows strict global lock order: Order -> Rider -> DispatchOffer.
    """
    now = timezone.now()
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

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=offer_ref["order_id"]).first()
        rider = Rider.objects.select_for_update().filter(id=rider_id).first()
        offer = DispatchOffer.objects.select_for_update().filter(id=offer_id).first()

        if not order or not rider or not offer:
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

        offer.status = OfferStatus.REJECTED
        offer.responded_at = now
        offer.save(update_fields=["status", "responded_at"])
        _decrement_reservation(rider)

        if order.status == OrderStatus.READY and order.assigned_rider_id is None:
            from apps.dispatch.worker import notify_worker

            DispatchJob.objects.create(
                order=order,
                job_type=JobType.DISPATCH_ORDER,
                run_at=now,
            )
            transaction.on_commit(notify_worker)
        return offer


def accept_offer(rider_id, offer_id, actor_user=None) -> tuple[DispatchOffer, Order]:
    """Concurrency-safe offer acceptance converting reservation -> active order.

    Strict global lock order to prevent deadlocks:
        1. Order (select_for_update)
        2. Rider (select_for_update)
        3. DispatchOffer (select_for_update)
    """
    now = timezone.now()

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

    deferred_error: AppAPIError | None = None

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
                _decrement_reservation(rider)
                if (
                    order.status == OrderStatus.READY
                    and order.assigned_rider_id is None
                ):
                    from apps.dispatch.worker import notify_worker

                    DispatchJob.objects.create(
                        order=order,
                        job_type=JobType.DISPATCH_ORDER,
                        run_at=now,
                    )
                    transaction.on_commit(notify_worker)
                deferred_error = AppAPIError(
                    "Offer has expired.",
                    code="OFFER_EXPIRED",
                    http_status=http_status.HTTP_409_CONFLICT,
                )
            elif order.status != OrderStatus.READY:
                offer.status = OfferStatus.CANCELLED
                offer.responded_at = now
                offer.save(update_fields=["status", "responded_at"])
                _decrement_reservation(rider)
                deferred_error = AppAPIError(
                    f"Order is not ready for assignment (status={order.status}).",
                    code="ORDER_NOT_READY",
                    http_status=http_status.HTTP_409_CONFLICT,
                )
            elif order.assigned_rider_id is not None:
                offer.status = OfferStatus.CANCELLED
                offer.responded_at = now
                offer.save(update_fields=["status", "responded_at"])
                _decrement_reservation(rider)
                deferred_error = AppAPIError(
                    "Order has already been assigned to another rider.",
                    code="ORDER_ALREADY_ASSIGNED",
                    http_status=http_status.HTTP_409_CONFLICT,
                )
            elif rider.active_orders_count >= rider.capacity:
                raise AppAPIError(
                    "Rider is already at full capacity.",
                    code="RIDER_AT_CAPACITY",
                    http_status=http_status.HTTP_409_CONFLICT,
                )
            else:
                # Atomically convert reservation into an active order
                offer.status = OfferStatus.ACCEPTED
                offer.responded_at = now
                offer.save(update_fields=["status", "responded_at"])

                order.assigned_rider = rider
                order.save(update_fields=["assigned_rider", "updated_at"])

                if rider.reserved_orders_count > 0:
                    rider.reserved_orders_count -= 1
                rider.active_orders_count += 1
                rider.save(update_fields=["reserved_orders_count", "active_orders_count"])

                # Cancel any other open offers (releasing their riders' reservations)
                release_pending_offers_for_order(
                    order,
                    new_status=OfferStatus.CANCELLED,
                    exclude_offer_id=offer.id,
                    now=now,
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

    if deferred_error is not None:
        raise deferred_error

    return offer, order