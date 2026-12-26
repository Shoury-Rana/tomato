"""Payment webhook endpoint with HMAC verification and idempotent processing."""

from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exceptions import error_response
from apps.orders.models import Order, OrderEvent, OrderStatus, PaymentStatus
from apps.orders.state_machine import _publish_status_event
from apps.payments.models import PaymentEvent
from apps.payments.serializers import PaymentWebhookSerializer
from apps.payments.verifier import verify_webhook_signature


class PaymentWebhookView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Payment webhook (HMAC-SHA256 verified & idempotent)",
        request=PaymentWebhookSerializer,
        responses={200: dict, 400: dict, 401: dict, 404: dict},
    )
    def post(self, request):
        raw_body = request.body
        sig_header = request.headers.get("X-Signature", "")

        is_valid, reason = verify_webhook_signature(
            raw_body=raw_body,
            header=sig_header,
            secret=settings.PAYMENT_WEBHOOK_SECRET,
            tolerance_seconds=int(settings.PAYMENT_WEBHOOK_TOLERANCE_SECONDS),
        )
        if not is_valid:
            return error_response(
                code="INVALID_WEBHOOK_SIGNATURE",
                message=reason,
                http_status=status.HTTP_401_UNAUTHORIZED,
            )

        serializer = PaymentWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data

        event_id = payload["id"]
        event_type = payload["type"]
        order_id = payload["data"]["order_id"]
        amount = Decimal(payload["data"]["amount"]).quantize(Decimal("0.01"))

        # Fast-path idempotency check
        if PaymentEvent.objects.filter(event_id=event_id).exists():
            return Response(
                {"status": "already_processed", "event_id": event_id},
                status=status.HTTP_200_OK,
            )

        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().filter(id=order_id).first()
                if not order:
                    return error_response(
                        code="ORDER_NOT_FOUND",
                        message="Order not found.",
                        http_status=status.HTTP_404_NOT_FOUND,
                    )

                if PaymentEvent.objects.filter(event_id=event_id).exists():
                    return Response(
                        {"status": "already_processed", "event_id": event_id},
                        status=status.HTTP_200_OK,
                    )

                if amount != order.total:
                    return error_response(
                        code="AMOUNT_MISMATCH",
                        message="Webhook payment amount does not match order total.",
                        http_status=status.HTTP_400_BAD_REQUEST,
                        details={
                            "expected": str(order.total),
                            "received": str(amount),
                        },
                    )

                PaymentEvent.objects.create(
                    event_id=event_id,
                    order=order,
                    event_type=event_type,
                    amount=amount,
                    raw_payload={
                        "id": event_id,
                        "type": event_type,
                        "data": {"order_id": str(order_id), "amount": str(amount)},
                    },
                )

                now = timezone.now()
                if (
                    event_type == "payment.succeeded"
                    and order.payment_status != PaymentStatus.SUCCEEDED
                ):
                    from_status = order.status
                    order.payment_status = PaymentStatus.SUCCEEDED
                    update_fields = ["payment_status", "updated_at"]
                    if order.status == OrderStatus.PLACED:
                        order.status = OrderStatus.ACCEPTED
                        order.accepted_at = now
                        update_fields.extend(["status", "accepted_at"])
                    order.save(update_fields=update_fields)

                    OrderEvent.objects.create(
                        order=order,
                        from_status=from_status,
                        to_status=order.status,
                        actor_id=event_id,
                        actor_role="PAYMENT_WEBHOOK",
                        metadata={"event_type": event_type, "amount": str(amount)},
                    )
                    oid = str(order.id)
                    transaction.on_commit(lambda: _publish_status_event(oid))
                elif (
                    event_type == "payment.failed"
                    and order.payment_status != PaymentStatus.SUCCEEDED
                ):
                    order.payment_status = PaymentStatus.FAILED
                    order.save(update_fields=["payment_status", "updated_at"])

        except IntegrityError:
            # Concurrent duplicate delivery hit the unique(event_id) constraint
            return Response(
                {"status": "already_processed", "event_id": event_id},
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "status": "processed",
                "event_id": event_id,
                "order_id": str(order.id),
                "order_status": order.status,
                "payment_status": order.payment_status,
            },
            status=status.HTTP_200_OK,
        )