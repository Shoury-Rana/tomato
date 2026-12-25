"""Custom User and actor profile models (Customer, Restaurant, Rider)."""

import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import CheckConstraint, F, Q


class UserRole(models.TextChoices):
    CUSTOMER = "CUSTOMER", "Customer"
    RESTAURANT = "RESTAURANT", "Restaurant"
    RIDER = "RIDER", "Rider"
    ADMIN = "ADMIN", "Admin"


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    role = models.CharField(
        max_length=20,
        choices=UserRole.choices,
        default=UserRole.CUSTOMER,
        db_index=True,
    )

    class Meta:
        db_table = "users"

    def __str__(self) -> str:
        return f"{self.username} ({self.role})"


class Customer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="customer_profile"
    )
    default_lat = models.FloatField(default=0.0)
    default_lng = models.FloatField(default=0.0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "customers"

    def __str__(self) -> str:
        return f"Customer {self.id}"


class Restaurant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="restaurants"
    )
    name = models.CharField(max_length=255)
    lat = models.FloatField()
    lng = models.FloatField()
    avg_prep_minutes = models.PositiveIntegerField(default=15)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "restaurants"

    def __str__(self) -> str:
        return f"{self.name} ({self.id})"


class Rider(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="rider_profile"
    )
    capacity = models.PositiveIntegerField(default=2)
    active_orders_count = models.PositiveIntegerField(default=0)
    reserved_orders_count = models.PositiveIntegerField(default=0)
    last_lat = models.FloatField(null=True, blank=True)
    last_lng = models.FloatField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "riders"
        constraints = [
            CheckConstraint(
                condition=Q(capacity__gte=1),
                name="rider_capacity_gte_1",
            ),
            CheckConstraint(
                condition=Q(active_orders_count__gte=0),
                name="rider_active_orders_gte_0",
            ),
            CheckConstraint(
                condition=Q(reserved_orders_count__gte=0),
                name="rider_reserved_orders_gte_0",
            ),
            CheckConstraint(
                condition=Q(active_orders_count__lte=F("capacity")),
                name="rider_active_orders_lte_capacity",
            ),
            CheckConstraint(
                condition=Q(
                    active_orders_count__lte=F("capacity") - F("reserved_orders_count")
                ),
                name="rider_active_plus_reserved_lte_capacity",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Rider {self.id} "
            f"(active={self.active_orders_count}, reserved={self.reserved_orders_count}/{self.capacity})"
        )
