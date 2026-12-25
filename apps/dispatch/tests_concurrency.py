"""G1: PostgreSQL concurrency integration tests for dispatch & payments."""

import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from decimal import Decimal

from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Customer, Restaurant, Rider, User, UserRole
from apps.common.exceptions import AppAPIError
from apps.dispatch.models import DispatchOffer, OfferStatus
from apps.dispatch.services import accept_offer
from apps.orders.models import Order, OrderStatus, PaymentStatus
from apps.payments.models import PaymentEvent

WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def _make_user(role: str) -> User:
    u = User.objects.create(username=f"conc_{role.lower()}_{uuid.uuid4().hex[:10]}", role=role)
    u.set_unusable_password()
    u.save(update_fields=["password"])
    return u


class DispatchConcurrencyTests(TransactionTestCase):
    """Real multi-threaded PostgreSQL tests verifying zero double-assignment & capacity invariants."""

    def _create_ready_order(self, customer: Customer, restaurant: Restaurant) -> Order:
        return Order.objects.create(
            customer=customer,
            restaurant=restaurant,
            status=OrderStatus.READY,
            payment_status=PaymentStatus.SUCCEEDED,
            total=Decimal("100.00"),
            items=[{"name": "Dosa", "qty": 1, "price": "100.00"}],
            delivery_lat=12.98,
            delivery_lng=77.60,
            idempotency_key=f"conc-{uuid.uuid4()}",
            request_hash=uuid.uuid4().hex,
            accepted_at=timezone.now(),
            ready_at=timezone.now(),
        )

    def test_concurrent_accept_same_order_allows_only_one_rider(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Conc Rest", lat=12.97, lng=77.59
        )
        order = self._create_ready_order(cust, rest)

        riders = [
            Rider.objects.create(
                user=_make_user(UserRole.RIDER), capacity=2, reserved_orders_count=1
            )
            for _ in range(5)
        ]
        offers = [
            DispatchOffer.objects.create(
                order=order,
                rider=r,
                status=OfferStatus.PENDING,
                expires_at=timezone.now() + timedelta(seconds=30),
            )
            for r in riders
        ]

        def try_accept(r_id, o_id):
            connections.close_all()
            try:
                accept_offer(r_id, o_id)
                return ("accepted", str(r_id))
            except AppAPIError as exc:
                return ("rejected", exc.error_code)
            finally:
                connections.close_all()

        results = []
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(try_accept, r.id, o.id) for r, o in zip(riders, offers)]
            for f in as_completed(futures):
                results.append(f.result())

        accepted = [r for r in results if r[0] == "accepted"]
        self.assertEqual(len(accepted), 1, f"Expected exactly 1 winner, got: {results}")
        self.assertEqual(
            DispatchOffer.objects.filter(order=order, status=OfferStatus.ACCEPTED).count(), 1
        )
        order.refresh_from_db()
        self.assertIsNotNone(order.assigned_rider_id)

    def test_concurrent_accept_never_exceeds_rider_capacity(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Cap Rest", lat=12.97, lng=77.59
        )
        rider = Rider.objects.create(
            user=_make_user(UserRole.RIDER), capacity=2, reserved_orders_count=0
        )

        orders = [self._create_ready_order(cust, rest) for _ in range(6)]
        offers = [
            DispatchOffer.objects.create(
                order=order,
                rider=rider,
                status=OfferStatus.PENDING,
                expires_at=timezone.now() + timedelta(seconds=30),
            )
            for order in orders
        ]

        def try_accept(r_id, o_id):
            connections.close_all()
            try:
                accept_offer(r_id, o_id)
                return "accepted"
            except AppAPIError:
                return "rejected"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(try_accept, rider.id, o.id) for o in offers]
            results = [f.result() for f in as_completed(futures)]

        self.assertEqual(results.count("accepted"), 2, f"Got: {results}")
        rider.refresh_from_db()
        self.assertEqual(rider.active_orders_count, 2)
        self.assertLessEqual(rider.active_orders_count, rider.capacity)

    @override_settings(PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET)
    def test_concurrent_duplicate_payment_webhooks_are_idempotent(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Pay Rest", lat=12.97, lng=77.59
        )
        order = Order.objects.create(
            customer=cust,
            restaurant=rest,
            status=OrderStatus.PLACED,
            payment_status=PaymentStatus.PENDING,
            total=Decimal("150.00"),
            items=[{"name": "Idli", "qty": 1, "price": "150.00"}],
            delivery_lat=12.98,
            delivery_lng=77.60,
            idempotency_key=f"pay-{uuid.uuid4()}",
            request_hash=uuid.uuid4().hex,
        )
        event_id = f"evt_conc_{uuid.uuid4().hex}"
        payload = {
            "id": event_id,
            "type": "payment.succeeded",
            "data": {"order_id": str(order.id), "amount": "150.00"},
        }
        raw = json.dumps(payload).encode("utf-8")
        ts = int(time.time())
        sig = hmac.new(
            WEBHOOK_SECRET.encode("utf-8"),
            f"{ts}.".encode("utf-8") + raw,
            hashlib.sha256,
        ).hexdigest()
        header = f"t={ts},v1={sig}"

        def send():
            connections.close_all()
            try:
                client = APIClient()
                resp = client.post(
                    "/api/payments/webhook",
                    data=raw,
                    content_type="application/json",
                    HTTP_X_SIGNATURE=header,
                )
                return resp.status_code, resp.data.get("status")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = [f.result() for f in as_completed([pool.submit(send) for _ in range(5)])]

        self.assertTrue(all(code == 200 for code, _ in results), results)
        self.assertEqual(PaymentEvent.objects.filter(event_id=event_id).count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.ACCEPTED)
        self.assertEqual(order.payment_status, PaymentStatus.SUCCEEDED)
