"""Comprehensive tests covering M1-M7 mandatory requirements."""

import hashlib
import hmac
import json
import time
import uuid
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Customer, Restaurant, Rider, User, UserRole
from apps.dispatch.models import DispatchJob, DispatchOffer, JobType, OfferStatus
from apps.dispatch.worker import process_one_job
from apps.orders.models import Order, OrderStatus, PaymentStatus
from apps.tracking.geo import (
    find_nearest_online_riders,
    remove_rider_location,
    update_rider_location,
)

WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def _sign_webhook(body_bytes: bytes, ts: int | None = None, secret: str = WEBHOOK_SECRET) -> str:
    t = int(time.time()) if ts is None else ts
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{t}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"t={t},v1={sig}"


@override_settings(
    ENABLE_EVAL_ENDPOINTS=True,
    PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET,
    DISPATCH_WORKER_AUTOSTART=False,
)
class TomatoCoreFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.created_rider_ids: list[str] = []

    def tearDown(self):
        for rid in self.created_rider_ids:
            remove_rider_location(rid)

    def _seed_actors(self, riders=2, restaurants=1, customers=1, capacity=2):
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
        self.assertEqual(resp.status_code, 201, resp.data)
        self.created_rider_ids.extend(r["id"] for r in resp.data["riders"])
        return resp.data

    def _auth(self, token: str):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _create_order(self, cust_token: str, rest_id: str, idem_key: str, total="250.00"):
        self._auth(cust_token)
        return self.client.post(
            "/api/orders",
            data={
                "restaurant_id": rest_id,
                "items": [{"name": "Biryani", "qty": 1, "price": total}],
                "total": total,
                "delivery_lat": 12.9816,
                "delivery_lng": 77.6046,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=idem_key,
        )

    def _send_payment_webhook(self, event_id: str, order_id: str, amount: str, ts=None, secret=WEBHOOK_SECRET):
        payload = {
            "id": event_id,
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": amount},
        }
        raw = json.dumps(payload).encode("utf-8")
        sig = _sign_webhook(raw, ts=ts, secret=secret)
        self.client.credentials()
        return self.client.post(
            "/api/payments/webhook",
            data=raw,
            content_type="application/json",
            HTTP_X_SIGNATURE=sig,
        )

    @override_settings(ENABLE_EVAL_ENDPOINTS=False)
    def test_eval_endpoint_disabled_by_default(self):
        resp = self.client.post(
            "/api/eval/actors",
            data={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.97, "lng": 77.59},
                "rider_capacity": 2,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIn("error", resp.data)
        self.assertEqual(resp.data["error"]["code"], "EVAL_DISABLED")

    def test_idempotent_order_creation_and_conflict(self):
        actors = self._seed_actors(riders=0)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        key = f"idem-{uuid.uuid4()}"

        r1 = self._create_order(cust["token"], rest["id"], key, total="199.50")
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.data["status"], "PLACED")
        self.assertEqual(r1.data["total"], 199.5)

        r2 = self._create_order(cust["token"], rest["id"], key, total="199.50")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.data["id"], r2.data["id"])

        # Same key with different payload -> 409
        r3 = self._create_order(cust["token"], rest["id"], key, total="299.50")
        self.assertEqual(r3.status_code, 409)
        self.assertEqual(r3.data["error"]["code"], "IDEMPOTENCY_KEY_REUSED")

    def test_payment_webhook_verification_and_idempotency(self):
        actors = self._seed_actors(riders=0)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]

        order_resp = self._create_order(cust["token"], rest["id"], f"idem-{uuid.uuid4()}", total="300.00")
        order_id = order_resp.data["id"]

        # Unpaid manual accept is rejected
        self._auth(rest["token"])
        unpaid = self.client.post(f"/api/orders/{order_id}/status", data={"status": "ACCEPTED"}, format="json")
        self.assertEqual(unpaid.status_code, 409)
        self.assertEqual(unpaid.data["error"]["code"], "PAYMENT_REQUIRED")

        # Forged signature -> 401
        forged = self._send_payment_webhook("evt-forged", order_id, "300.00", secret="wrong_secret")
        self.assertEqual(forged.status_code, 401)

        # Stale timestamp replay -> 401
        stale = self._send_payment_webhook("evt-stale", order_id, "300.00", ts=int(time.time()) - 600)
        self.assertEqual(stale.status_code, 401)

        # Amount mismatch -> 400
        mismatch = self._send_payment_webhook("evt-bad-amt", order_id, "10.00")
        self.assertEqual(mismatch.status_code, 400)

        # Valid webhook -> 200 and PLACED -> ACCEPTED
        ok = self._send_payment_webhook("evt-ok-1", order_id, "300.00")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.data["status"], "processed")
        self.assertEqual(ok.data["order_status"], "ACCEPTED")

        # Duplicate event_id -> 200 already_processed
        dup = self._send_payment_webhook("evt-ok-1", order_id, "300.00")
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.data["status"], "already_processed")

    def test_full_dispatch_accept_expire_reassign_and_delivery(self):
        actors = self._seed_actors(riders=2, restaurants=1, customers=1, capacity=2)
        rest = actors["restaurants"][0]
        cust = actors["customers"][0]
        rider_near = actors["riders"][0]
        rider_far = actors["riders"][1]

        rest_obj = Restaurant.objects.get(id=rest["id"])
        # Place rider_near closer than rider_far
        update_rider_location(rider_near["id"], rest_obj.lat + 0.001, rest_obj.lng)
        update_rider_location(rider_far["id"], rest_obj.lat + 0.01, rest_obj.lng)

        order_resp = self._create_order(cust["token"], rest["id"], f"idem-{uuid.uuid4()}", total="420.00")
        order_id = order_resp.data["id"]
        self._send_payment_webhook(f"evt-{uuid.uuid4()}", order_id, "420.00")

        # Restaurant marks READY -> enqueues DispatchJob (does NOT dispatch inside HTTP request)
        self._auth(rest["token"])
        ready_resp = self.client.post(f"/api/orders/{order_id}/status", data={"status": "READY"}, format="json")
        self.assertEqual(ready_resp.status_code, 200)
        self.assertEqual(ready_resp.data["status"], "READY")
        self.assertEqual(DispatchOffer.objects.filter(order_id=order_id).count(), 0)
        self.assertTrue(
            DispatchJob.objects.filter(order_id=order_id, job_type=JobType.DISPATCH_ORDER, status="PENDING").exists()
        )

        # Worker runs -> offers nearest rider
        self.assertTrue(process_one_job())
        self._auth(rider_near["token"])
        offers_near = self.client.get(f"/api/riders/{rider_near['id']}/offers")
        self.assertEqual(offers_near.status_code, 200)
        self.assertEqual(len(offers_near.data["offers"]), 1)
        first_offer_id = offers_near.data["offers"][0]["offer_id"]

        # Simulate expiry of first offer -> reassigns to rider_far
        DispatchOffer.objects.filter(id=first_offer_id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        DispatchJob.objects.filter(
            offer_id=first_offer_id, job_type=JobType.EXPIRE_OFFER
        ).update(run_at=timezone.now() - timedelta(seconds=1))
        self.assertTrue(process_one_job())  # EXPIRE_OFFER
        self.assertTrue(process_one_job())  # DISPATCH_ORDER

        self._auth(rider_far["token"])
        offers_far = self.client.get(f"/api/riders/{rider_far['id']}/offers")
        self.assertEqual(len(offers_far.data["offers"]), 1)
        second_offer_id = offers_far.data["offers"][0]["offer_id"]

        # Accept second offer
        accept_resp = self.client.post(f"/api/riders/{rider_far['id']}/offers/{second_offer_id}/accept")
        self.assertEqual(accept_resp.status_code, 200)
        rider_obj = Rider.objects.get(id=rider_far["id"])
        self.assertEqual(rider_obj.active_orders_count, 1)

        # Pick up & deliver -> rider capacity decremented back to 0
        pickup = self.client.post(f"/api/orders/{order_id}/status", data={"status": "PICKED_UP"}, format="json")
        self.assertEqual(pickup.status_code, 200)
        delivered = self.client.post(f"/api/orders/{order_id}/status", data={"status": "DELIVERED"}, format="json")
        self.assertEqual(delivered.status_code, 200)
        rider_obj.refresh_from_db()
        self.assertEqual(rider_obj.active_orders_count, 0)

    def test_rider_offline_after_heartbeat_cleared(self):
        actors = self._seed_actors(riders=1)
        rider = actors["riders"][0]
        rest = Restaurant.objects.get(id=actors["restaurants"][0]["id"])
        update_rider_location(rider["id"], rest.lat, rest.lng)
        found = find_nearest_online_riders(rest.lat, rest.lng, radius_km=5.0)
        self.assertTrue(any(r["rider_id"] == rider["id"] for r in found))

        # Remove heartbeat key (simulates 60s TTL expiration)
        from apps.tracking.geo import _hb_key, get_redis_client
        get_redis_client().delete(_hb_key(rider["id"]))
        found_after = find_nearest_online_riders(rest.lat, rest.lng, radius_km=5.0)
        self.assertFalse(any(r["rider_id"] == rider["id"] for r in found_after))

    def test_illegal_state_transition_rejected(self):
        actors = self._seed_actors(riders=0)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        order_id = self._create_order(cust["token"], rest["id"], f"idem-{uuid.uuid4()}").data["id"]

        self._auth(cust["token"])
        bad = self.client.post(f"/api/orders/{order_id}/status", data={"status": "DELIVERED"}, format="json")
        self.assertEqual(bad.status_code, 409)
        self.assertEqual(bad.data["error"]["code"], "INVALID_TRANSITION")

    def test_support_endpoint_grounded_response(self):
        actors = self._seed_actors(riders=0)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        order_id = self._create_order(cust["token"], rest["id"], f"idem-{uuid.uuid4()}").data["id"]

        self._auth(cust["token"])
        with override_settings(LLM_API_KEY=""):
            resp = self.client.post(
                "/api/support/ask",
                data={"order_id": order_id, "question": "Where is my order?"},
                format="json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "PLACED")
        self.assertEqual(resp.data["delay_reason"]["reason_code"], "PAYMENT_PENDING")
        self.assertEqual(resp.data["mode"], "deterministic_fallback")
        self.assertGreaterEqual(len(resp.data["tool_calls"]), 3)

    def test_sse_requires_bearer_token(self):
        actors = self._seed_actors(riders=0)
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        order_id = self._create_order(cust["token"], rest["id"], f"idem-{uuid.uuid4()}").data["id"]

        # Without header (and query-string token MUST NOT work)
        self.client.credentials()
        resp = self.client.get(f"/api/orders/{order_id}/track?token={cust['token']}")
        self.assertEqual(resp.status_code, 401)
