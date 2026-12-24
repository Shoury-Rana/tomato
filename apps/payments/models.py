"""PaymentEvent model for idempotent webhook processing."""

import uuid

from django.db import models

from apps.orders.models import Order


class PaymentEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_id = models.CharField(max_length=255, unique=True, db_index=True)
    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="payment_events"
    )
    event_type = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    raw_payload = models.JSONField(default=dict)
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payment_events"

    def __str__(self) -> str:
        return f"PaymentEvent {self.event_id} ({self.event_type})"
