"""DispatchOffer and DispatchJob outbox models with strict DB invariants."""

import uuid

from django.db import models
from django.db.models import Q, UniqueConstraint

from apps.accounts.models import Rider
from apps.orders.models import Order


class OfferStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    ACCEPTED = "ACCEPTED", "Accepted"
    EXPIRED = "EXPIRED", "Expired"
    REJECTED = "REJECTED", "Rejected"
    CANCELLED = "CANCELLED", "Cancelled"


class JobType(models.TextChoices):
    DISPATCH_ORDER = "DISPATCH_ORDER", "Dispatch Order"
    EXPIRE_OFFER = "EXPIRE_OFFER", "Expire Offer"


class JobStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    RUNNING = "RUNNING", "Running"
    DONE = "DONE", "Done"
    FAILED = "FAILED", "Failed"


class DispatchOffer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="dispatch_offers"
    )
    rider = models.ForeignKey(
        Rider, on_delete=models.CASCADE, related_name="dispatch_offers"
    )
    status = models.CharField(
        max_length=20,
        choices=OfferStatus.choices,
        default=OfferStatus.PENDING,
        db_index=True,
    )
    distance_km = models.FloatField(default=0.0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "dispatch_offers"
        constraints = [
            UniqueConstraint(
                fields=["order"],
                condition=Q(status=OfferStatus.ACCEPTED),
                name="one_accepted_offer_per_order",
            ),
            UniqueConstraint(
                fields=["order", "rider"],
                name="one_offer_per_order_rider",
            ),
        ]
        indexes = [
            models.Index(fields=["rider", "status", "expires_at"]),
            models.Index(fields=["order", "status"]),
        ]

    def __str__(self) -> str:
        return f"Offer {self.id} order={self.order_id} rider={self.rider_id} [{self.status}]"


class DispatchJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="dispatch_jobs"
    )
    offer = models.ForeignKey(
        DispatchOffer,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="jobs",
    )
    job_type = models.CharField(max_length=32, choices=JobType.choices)
    status = models.CharField(
        max_length=20,
        choices=JobStatus.choices,
        default=JobStatus.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=20)
    run_at = models.DateTimeField(db_index=True)
    locked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    locked_by = models.CharField(max_length=128, blank=True, default="")
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "dispatch_jobs"
        indexes = [
            models.Index(fields=["status", "run_at"]),
            models.Index(fields=["status", "locked_at"]),
        ]

    def __str__(self) -> str:
        return f"Job {self.id} [{self.job_type}/{self.status}] order={self.order_id}"
