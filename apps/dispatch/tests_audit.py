"""Phase 4 audit tests: security, SSE, cancellation, leases, reservations, AI support."""

import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Customer, Restaurant, Rider, User, UserRole
from apps.common.exceptions import AppAPIError
from apps.dispatch.models import (
    DispatchJob,
    DispatchOffer,
    JobStatus,
    JobType,
    OfferStatus,
)
from apps.dispatch.services import (
    MAX_DISPATCH_ATTEMPTS,
    accept_offer,
    create_next_offer_for_order,
    reject_offer,
)
from apps.dispatch.worker import process_one_job, recover_stale_jobs
from apps.orders.models import Order, OrderStatus, PaymentStatus
from apps.orders.state_machine import transition_order_status
from apps.support.llm import answer_support_question
from apps.support.tools import classify_delay_reason
from apps.tracking.geo import remove_rider_location, update_rider_location
from apps.tracking.views import _load_order_and_snapshot_sync


def _make_user(role: str) -> User:
    u = User.objects.create(
        username=f"aud_{role.lower()}_{uuid.uuid4().hex[:10]}", role=role
    )
    u.set_unusable_password()
    u.save(update_fields=["password"])
    return u


@override_settings(ENABLE_EVAL_ENDPOINTS=True, DISPATCH_WORKER_AUTOSTART=False)
class AuditIntegrationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.rider_ids: list[str] = []

    def tearDown(self):
        for rid in self.rider_ids:
            remove_rider_location(rid)

    def _seed(self, riders=2, restaurants=1, customers=2, capacity=2):
        resp = self.client.post(
            "/api/eval/actors",
            data={
                "riders": riders,
                "restaurants": restaurants,
                "customers": customers,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": capacity,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.rider_ids.extend(r["id"] for r in resp.data["riders"])
        return resp.data

    def _create_order(self, cust: Customer, rest: Restaurant, status=OrderStatus.READY, pay=PaymentStatus.SUCCEEDED):
        now = timezone.now()
        return Order.objects.create(
            customer=cust,
            restaurant=rest,
            status=status,
            payment_status=pay,
            total=Decimal("100.00"),
            items=[{"name": "Item", "qty": 1, "price": "100.00"}],
            delivery_lat=12.98,
            delivery_lng=77.60,
            idempotency_key=f"aud-{uuid.uuid4()}",
            request_hash=uuid.uuid4().hex,
            accepted_at=now if status != OrderStatus.PLACED else None,
            ready_at=now if status in {OrderStatus.READY, OrderStatus.PICKED_UP, OrderStatus.DELIVERED} else None,
            picked_up_at=now if status in {OrderStatus.PICKED_UP, OrderStatus.DELIVERED} else None,
        )

    def test_wrong_rider_location_update_forbidden(self):
        actors = self._seed(riders=2, restaurants=0, customers=0)
        r1, r2 = actors["riders"][0], actors["riders"][1]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {r1['token']}")
        resp = self.client.post(
            f"/api/riders/{r2['id']}/location",
            data={"lat": 12.97, "lng": 77.59},
            format="json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["error"]["code"], "FORBIDDEN")

    def test_mismatched_order_total_rejected(self):
        actors = self._seed(riders=0, restaurants=1, customers=1)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {cust['token']}")
        resp = self.client.post(
            "/api/orders",
            data={
                "restaurant_id": rest["id"],
                "items": [{"name": "Pizza", "qty": 2, "price": "150.00"}],
                "total": "10.00",
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"bad-total-{uuid.uuid4()}",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("total", resp.data["error"]["details"])

    def test_sse_unauthorized_customer_and_reconnect_snapshot(self):
        actors = self._seed(riders=1, restaurants=1, customers=2)
        c1 = Customer.objects.get(id=actors["customers"][0]["id"])
        c2 = Customer.objects.get(id=actors["customers"][1]["id"])
        rest = Restaurant.objects.get(id=actors["restaurants"][0]["id"])
        rider = Rider.objects.get(id=actors["riders"][0]["id"])
        update_rider_location(str(rider.id), rest.lat, rest.lng)

        order = self._create_order(c1, rest, status=OrderStatus.PICKED_UP)
        order.assigned_rider = rider
        order.save(update_fields=["assigned_rider"])

        # Wrong customer rejected with 403
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {actors['customers'][1]['token']}")
        resp = self.client.get(f"/api/orders/{order.id}/track")
        self.assertEqual(resp.status_code, 403)

        # Reconnect snapshot for owner customer includes current status, rider location & ETA
        snap, err = _load_order_and_snapshot_sync(order.id, c1.user)
        self.assertIsNone(err)
        self.assertEqual(snap["status"], OrderStatus.PICKED_UP)
        self.assertEqual(snap["assigned_rider_id"], str(rider.id))
        self.assertIsNotNone(snap["rider_location"])
        self.assertIn("eta_seconds", snap["eta"])

    def test_cancellation_releases_pending_reservation_and_active_capacity(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Cancel Rest", lat=12.97, lng=77.59
        )
        rider = Rider.objects.create(user=_make_user(UserRole.RIDER), capacity=2)
        self.rider_ids.append(str(rider.id))
        update_rider_location(str(rider.id), rest.lat, rest.lng)

        # Case 1: cancel READY order with PENDING offer -> reservation released
        o1 = self._create_order(cust, rest, status=OrderStatus.READY)
        offer = create_next_offer_for_order(o1.id)
        self.assertIsNotNone(offer)
        rider.refresh_from_db()
        self.assertEqual(rider.reserved_orders_count, 1)

        transition_order_status(o1.id, OrderStatus.CANCELLED, actor_user=rest.owner)
        rider.refresh_from_db()
        offer.refresh_from_db()
        self.assertEqual(rider.reserved_orders_count, 0)
        self.assertEqual(offer.status, OfferStatus.CANCELLED)

        # Case 2: cancel READY order after rider accepted -> active_orders_count released
        o2 = self._create_order(cust, rest, status=OrderStatus.READY)
        offer2 = create_next_offer_for_order(o2.id)
        accept_offer(rider.id, offer2.id)
        rider.refresh_from_db()
        self.assertEqual(rider.active_orders_count, 1)
        self.assertEqual(rider.reserved_orders_count, 0)

        transition_order_status(o2.id, OrderStatus.CANCELLED, actor_user=rest.owner)
        rider.refresh_from_db()
        self.assertEqual(rider.active_orders_count, 0)

    def test_reject_offer_and_late_expired_accept_release_reservation(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Rej Rest", lat=12.97, lng=77.59
        )
        r1 = Rider.objects.create(user=_make_user(UserRole.RIDER), capacity=1)
        r2 = Rider.objects.create(user=_make_user(UserRole.RIDER), capacity=1)
        self.rider_ids.extend([str(r1.id), str(r2.id)])
        update_rider_location(str(r1.id), rest.lat + 0.001, rest.lng)
        update_rider_location(str(r2.id), rest.lat + 0.005, rest.lng)

        order = self._create_order(cust, rest, status=OrderStatus.READY)
        offer1 = create_next_offer_for_order(order.id)
        self.assertEqual(offer1.rider_id, r1.id)
        r1.refresh_from_db()
        self.assertEqual(r1.reserved_orders_count, 1)

        # Reject releases r1 reservation and enqueues reassignment
        reject_offer(r1.id, offer1.id)
        r1.refresh_from_db()
        self.assertEqual(r1.reserved_orders_count, 0)

        offer2 = create_next_offer_for_order(order.id)
        self.assertEqual(offer2.rider_id, r2.id)
        r2.refresh_from_db()
        self.assertEqual(r2.reserved_orders_count, 1)

        # Expire offer2, late accept must fail 409 and release r2 reservation
        DispatchOffer.objects.filter(id=offer2.id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with self.assertRaises(AppAPIError) as ctx:
            accept_offer(r2.id, offer2.id)
        self.assertEqual(ctx.exception.error_code, "OFFER_EXPIRED")
        r2.refresh_from_db()
        self.assertEqual(r2.reserved_orders_count, 0)

    def test_stale_running_job_recovery_respects_active_leases(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Lease Rest", lat=12.97, lng=77.59
        )
        order = self._create_order(cust, rest, status=OrderStatus.READY)
        now = timezone.now()

        # Active job locked 5s ago -> MUST NOT be reclaimed
        active_job = DispatchJob.objects.create(
            order=order,
            job_type=JobType.DISPATCH_ORDER,
            status=JobStatus.RUNNING,
            run_at=now - timedelta(seconds=10),
            locked_at=now - timedelta(seconds=5),
            locked_by="healthy-worker",
            attempts=1,
        )
        # Stale job locked 120s ago -> MUST be reclaimed
        stale_job = DispatchJob.objects.create(
            order=order,
            job_type=JobType.DISPATCH_ORDER,
            status=JobStatus.RUNNING,
            run_at=now - timedelta(seconds=150),
            locked_at=now - timedelta(seconds=120),
            locked_by="dead-worker",
            attempts=1,
        )

        recovered = recover_stale_jobs(lease_seconds=60)
        self.assertEqual(recovered, 1)
        active_job.refresh_from_db()
        stale_job.refresh_from_db()
        self.assertEqual(active_job.status, JobStatus.RUNNING)
        self.assertEqual(active_job.locked_by, "healthy-worker")
        self.assertEqual(stale_job.status, JobStatus.PENDING)
        self.assertEqual(stale_job.locked_by, "")

    def test_all_delay_classification_branches(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT),
            name="Delay Rest",
            lat=12.9716,
            lng=77.5946,
            avg_prep_minutes=10,
        )
        rider = Rider.objects.create(user=_make_user(UserRole.RIDER), capacity=2)
        self.rider_ids.append(str(rider.id))
        now = timezone.now()

        # CANCELLED & DELIVERED
        o_cancel = self._create_order(cust, rest, status=OrderStatus.CANCELLED)
        self.assertEqual(classify_delay_reason(o_cancel)["reason_code"], "CANCELLED")
        o_deliv = self._create_order(cust, rest, status=OrderStatus.DELIVERED)
        self.assertEqual(classify_delay_reason(o_deliv)["reason_code"], "DELIVERED")

        # PAYMENT_PENDING
        o_placed = self._create_order(cust, rest, status=OrderStatus.PLACED, pay=PaymentStatus.PENDING)
        self.assertEqual(classify_delay_reason(o_placed)["reason_code"], "PAYMENT_PENDING")

        # ON_TIME (ACCEPTED) and RESTAURANT_PREP_DELAY
        o_acc = self._create_order(cust, rest, status=OrderStatus.ACCEPTED)
        self.assertEqual(classify_delay_reason(o_acc)["reason_code"], "ON_TIME")
        o_acc.accepted_at = now - timedelta(minutes=25)
        o_acc.save(update_fields=["accepted_at"])
        self.assertEqual(classify_delay_reason(o_acc)["reason_code"], "RESTAURANT_PREP_DELAY")

        # WAITING_FOR_RIDER, WAITING_FOR_RIDER_ACCEPTANCE, OFFER_TIMEOUT_REASSIGN
        o_ready = self._create_order(cust, rest, status=OrderStatus.READY)
        self.assertEqual(classify_delay_reason(o_ready)["reason_code"], "WAITING_FOR_RIDER")
        off = DispatchOffer.objects.create(
            order=o_ready, rider=rider, status=OfferStatus.PENDING, expires_at=now + timedelta(seconds=30)
        )
        self.assertEqual(classify_delay_reason(o_ready)["reason_code"], "WAITING_FOR_RIDER_ACCEPTANCE")
        off.status = OfferStatus.EXPIRED
        off.save(update_fields=["status"])
        self.assertEqual(classify_delay_reason(o_ready)["reason_code"], "OFFER_TIMEOUT_REASSIGN")

        # RIDER_PICKUP_DELAY
        o_ready.assigned_rider = rider
        o_ready.ready_at = now - timedelta(minutes=15)
        o_ready.save(update_fields=["assigned_rider", "ready_at"])
        self.assertEqual(classify_delay_reason(o_ready)["reason_code"], "RIDER_PICKUP_DELAY")

        # RIDER_OFFLINE, LONG_ROUTE, ON_TIME (PICKED_UP)
        o_pick = self._create_order(cust, rest, status=OrderStatus.PICKED_UP)
        o_pick.assigned_rider = rider
        o_pick.save(update_fields=["assigned_rider"])
        remove_rider_location(str(rider.id))
        self.assertEqual(classify_delay_reason(o_pick)["reason_code"], "RIDER_OFFLINE")

        update_rider_location(str(rider.id), 12.90, 77.50)  # >5km away
        self.assertEqual(classify_delay_reason(o_pick)["reason_code"], "LONG_ROUTE")

        update_rider_location(str(rider.id), o_pick.delivery_lat, o_pick.delivery_lng)
        self.assertEqual(classify_delay_reason(o_pick)["reason_code"], "ON_TIME")

    @override_settings(LLM_API_KEY="test-key", LLM_BASE_URL="https://example.invalid/v1/chat/completions")
    def test_mocked_llm_tool_calling_and_api_failure_fallback(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="AI Rest", lat=12.97, lng=77.59
        )
        order = self._create_order(cust, rest, status=OrderStatus.ACCEPTED)

        # Turn 1 requests tool call; Turn 2 returns grounded answer
        turn1 = MagicMock()
        turn1.raise_for_status.return_value = None
        turn1.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_order_status", "arguments": "{}"},
                            }
                        ],
                    }
                }
            ]
        }
        turn2 = MagicMock()
        turn2.raise_for_status.return_value = None
        turn2.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": f"Order {order.id} is currently ACCEPTED.",
                    }
                }
            ]
        }

        with patch("apps.support.llm.httpx.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value.__enter__.return_value
            mock_client.post.side_effect = [turn1, turn2]
            res = answer_support_question(order, "Where is my order?")
            self.assertEqual(res["mode"], "llm_tool_calling")
            self.assertEqual(res["status"], "ACCEPTED")
            self.assertEqual(len(res["tool_calls"]), 1)
            self.assertEqual(res["tool_calls"][0]["tool"], "get_order_status")
            # Confirm tool_choice="required" was sent on turn 1
            first_payload = mock_client.post.call_args_list[0].kwargs["json"]
            self.assertEqual(first_payload["tool_choice"], "required")

        # API failure gracefully falls back to deterministic responder
        with patch("apps.support.llm.httpx.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value.__enter__.return_value
            mock_client.post.side_effect = RuntimeError("upstream timeout")
            res_fb = answer_support_question(order, "Where is my order?")
            self.assertEqual(res_fb["mode"], "deterministic_fallback")
            self.assertEqual(res_fb["status"], "ACCEPTED")

    @override_settings(PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test")
    def test_order_omitted_total_numeric_price_and_ready_cancel_releases_reservation(self):
        actors = self._seed(riders=1, restaurants=1, customers=1, capacity=1)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        rider = Rider.objects.get(id=actors["riders"][0]["id"])
        rest_obj = Restaurant.objects.get(id=rest["id"])
        update_rider_location(str(rider.id), rest_obj.lat, rest_obj.lng)

        # Omit total and pass numeric price -> server computes 2 * 125.5 = 251.0
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {cust['token']}")
        create_resp = self.client.post(
            "/api/orders",
            data={
                "restaurant_id": rest["id"],
                "items": [{"name": "Biryani", "qty": 2, "price": 125.5}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"num-{uuid.uuid4()}",
        )
        self.assertEqual(create_resp.status_code, 201)
        self.assertEqual(create_resp.data["total"], 251.0)
        order_id = create_resp.data["id"]

        # Pay via signed webhook
        raw = json.dumps(
            {
                "id": f"evt_num_{uuid.uuid4().hex}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": 251.0},
            }
        ).encode("utf-8")
        ts = int(time.time())
        sig = hmac.new(
            b"whsec_aiopen_r2_test", f"{ts}.".encode("utf-8") + raw, hashlib.sha256
        ).hexdigest()
        self.client.credentials()
        pay_resp = self.client.post(
            "/api/payments/webhook",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE=f"t={ts},v1={sig}",
        )
        self.assertEqual(pay_resp.status_code, 200)

        # Mark READY -> dispatch worker reserves rider
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {rest['token']}")
        ready_resp = self.client.post(
            f"/api/orders/{order_id}/status", data={"status": "READY"}, format="json"
        )
        self.assertEqual(ready_resp.status_code, 200)
        self.assertTrue(process_one_job())
        rider.refresh_from_db()
        self.assertEqual(rider.reserved_orders_count, 1)

        # Cancel READY order via HTTP -> offer cancelled & reservation released
        cancel_resp = self.client.post(
            f"/api/orders/{order_id}/status", data={"status": "CANCELLED"}, format="json"
        )
        self.assertEqual(cancel_resp.status_code, 200)
        rider.refresh_from_db()
        self.assertEqual(rider.reserved_orders_count, 0)
        self.assertEqual(
            DispatchOffer.objects.filter(order_id=order_id, status=OfferStatus.CANCELLED).count(),
            1,
        )

    @override_settings(PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test")
    def test_payment_webhook_signature_edge_cases_and_cancelled_order(self):
        actors = self._seed(riders=0, restaurants=1, customers=1)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {cust['token']}")
        order_id = self.client.post(
            "/api/orders",
            data={
                "restaurant_id": rest["id"],
                "items": [{"name": "Tea", "qty": 1, "price": "100.00"}],
                "total": "100.00",
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"wh-edge-{uuid.uuid4()}",
        ).data["id"]

        raw = json.dumps(
            {
                "id": f"evt_edge_{uuid.uuid4().hex}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": "100.00"},
            }
        ).encode("utf-8")

        self.client.credentials()
        # Missing X-Signature -> 401
        r_missing = self.client.post("/api/payments/webhook", data=raw, content_type="application/json")
        self.assertEqual(r_missing.status_code, 401)
        self.assertEqual(r_missing.data["error"]["code"], "INVALID_WEBHOOK_SIGNATURE")

        # Malformed X-Signature -> 401
        r_bad = self.client.post(
            "/api/payments/webhook",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE="not-valid",
        )
        self.assertEqual(r_bad.status_code, 401)

        # Future timestamp (+600s) -> 401
        future_ts = int(time.time()) + 600
        future_sig = hmac.new(
            b"whsec_aiopen_r2_test", f"{future_ts}.".encode("utf-8") + raw, hashlib.sha256
        ).hexdigest()
        r_future = self.client.post(
            "/api/payments/webhook",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE=f"t={future_ts},v1={future_sig}",
        )
        self.assertEqual(r_future.status_code, 401)

        # Cancel order, then deliver valid payment.succeeded -> must NOT resurrect CANCELLED order
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {cust['token']}")
        c_resp = self.client.post(
            f"/api/orders/{order_id}/status", data={"status": "CANCELLED"}, format="json"
        )
        self.assertEqual(c_resp.status_code, 200)

        ts = int(time.time())
        sig = hmac.new(
            b"whsec_aiopen_r2_test", f"{ts}.".encode("utf-8") + raw, hashlib.sha256
        ).hexdigest()
        self.client.credentials()
        ok_resp = self.client.post(
            "/api/payments/webhook",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE=f"t={ts},v1={sig}",
        )
        self.assertEqual(ok_resp.status_code, 200)
        order = Order.objects.get(id=order_id)
        self.assertEqual(order.payment_status, PaymentStatus.SUCCEEDED)
        self.assertEqual(order.status, OrderStatus.CANCELLED)

    def test_dispatch_stops_retrying_at_max_attempts(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        # Remote coordinates far from Bengaluru so no rider is within 25km
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Far Rest", lat=45.0, lng=45.0
        )
        order = self._create_order(cust, rest, status=OrderStatus.READY)
        DispatchJob.objects.create(
            order=order, job_type=JobType.DISPATCH_ORDER, run_at=timezone.now()
        )
        for _ in range(MAX_DISPATCH_ATTEMPTS):
            self.assertIsNone(create_next_offer_for_order(order.id))
        self.assertEqual(
            DispatchJob.objects.filter(order=order, job_type=JobType.DISPATCH_ORDER).count(),
            MAX_DISPATCH_ATTEMPTS,
        )
        self.assertEqual(DispatchOffer.objects.filter(order=order).count(), 0)

    def test_order_detail_role_access_and_json_404_when_debug_false(self):
        actors = self._seed(riders=2, restaurants=1, customers=1, capacity=1)
        rest = Restaurant.objects.get(id=actors["restaurants"][0]["id"])
        cust = Customer.objects.get(id=actors["customers"][0]["id"])
        r1 = actors["riders"][0]
        r2 = actors["riders"][1]
        update_rider_location(r1["id"], rest.lat, rest.lng)
        update_rider_location(r2["id"], rest.lat + 0.01, rest.lng + 0.01)

        order = self._create_order(cust, rest, status=OrderStatus.READY)
        offer = create_next_offer_for_order(order.id)
        self.assertIsNotNone(offer)
        offered_rider = r1 if str(offer.rider_id) == r1["id"] else r2
        other_rider = r2 if offered_rider == r1 else r1

        # Owning restaurant -> 200
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {actors['restaurants'][0]['token']}")
        self.assertEqual(self.client.get(f"/api/orders/{order.id}").status_code, 200)

        # Rider with only an unaccepted PENDING offer -> 403
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {offered_rider['token']}")
        self.assertEqual(self.client.get(f"/api/orders/{order.id}").status_code, 403)

        # Accept -> assigned rider gets 200, unrelated rider gets 403
        accept_offer(offered_rider["id"], offer.id)
        self.assertEqual(self.client.get(f"/api/orders/{order.id}").status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {other_rider['token']}")
        self.assertEqual(self.client.get(f"/api/orders/{order.id}").status_code, 403)

        # Non-UUID /api/ path returns JSON error envelope when DEBUG=False
        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"]):
            resp_404 = self.client.get("/api/orders/not-a-uuid")
        self.assertEqual(resp_404.status_code, 404)
        self.assertEqual(resp_404.json()["error"]["code"], "NOT_FOUND")


class DispatchReservationConcurrencyTests(TransactionTestCase):
    """Concurrent dispatch workers must never over-reserve a rider's capacity."""

    def setUp(self):
        self.rider_ids: list[str] = []

    def tearDown(self):
        for rid in self.rider_ids:
            remove_rider_location(rid)

    def test_concurrent_dispatch_workers_respect_pending_reservations(self):
        cust = Customer.objects.create(user=_make_user(UserRole.CUSTOMER))
        rest = Restaurant.objects.create(
            owner=_make_user(UserRole.RESTAURANT), name="Resv Rest", lat=12.97, lng=77.59
        )
        rider = Rider.objects.create(user=_make_user(UserRole.RIDER), capacity=2)
        self.rider_ids.append(str(rider.id))
        update_rider_location(str(rider.id), rest.lat, rest.lng)

        orders = [
            Order.objects.create(
                customer=cust,
                restaurant=rest,
                status=OrderStatus.READY,
                payment_status=PaymentStatus.SUCCEEDED,
                total=Decimal("100.00"),
                items=[{"name": "Idli", "qty": 1, "price": "100.00"}],
                delivery_lat=12.98,
                delivery_lng=77.60,
                idempotency_key=f"resv-{uuid.uuid4()}",
                request_hash=uuid.uuid4().hex,
                accepted_at=timezone.now(),
                ready_at=timezone.now(),
            )
            for _ in range(6)
        ]
        for o in orders:
            DispatchJob.objects.create(
                order=o, job_type=JobType.DISPATCH_ORDER, run_at=timezone.now()
            )

        def run_worker():
            connections.close_all()
            count = 0
            try:
                while process_one_job():
                    count += 1
            finally:
                connections.close_all()
            return count

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(run_worker) for _ in range(4)]
            for f in as_completed(futures):
                f.result()

        rider.refresh_from_db()
        pending_count = DispatchOffer.objects.filter(
            rider=rider, status=OfferStatus.PENDING
        ).count()
        self.assertEqual(pending_count, 2)
        self.assertEqual(rider.reserved_orders_count, 2)
        self.assertLessEqual(
            rider.active_orders_count + rider.reserved_orders_count, rider.capacity
        )