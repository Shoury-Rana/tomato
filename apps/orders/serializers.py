"""Serializers for orders and state transitions."""

from decimal import Decimal

from rest_framework import serializers

from apps.orders.models import Order, OrderStatus


class OrderItemSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    qty = serializers.IntegerField(min_value=1, max_value=100, default=1)
    price = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal("0.00")
    )


class CreateOrderSerializer(serializers.Serializer):
    restaurant_id = serializers.UUIDField()
    items = OrderItemSerializer(many=True, allow_empty=False)
    total = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=False,
    )
    delivery_lat = serializers.FloatField(min_value=-90.0, max_value=90.0)
    delivery_lng = serializers.FloatField(min_value=-180.0, max_value=180.0)

    def validate(self, attrs):
        computed_total = sum(
            item["price"] * item["qty"] for item in attrs["items"]
        )
        if "total" in attrs and attrs["total"] is not None:
            attrs["total"] = Decimal(attrs["total"]).quantize(Decimal("0.01"))
        else:
            attrs["total"] = Decimal(computed_total).quantize(Decimal("0.01"))
        if attrs["total"] <= Decimal("0.00"):
            raise serializers.ValidationError({"total": "Order total must be > 0."})
        return attrs


class OrderStatusTransitionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=OrderStatus.choices)


class OrderSerializer(serializers.ModelSerializer):
    customer_id = serializers.UUIDField(read_only=True)
    restaurant_id = serializers.UUIDField(read_only=True)
    assigned_rider_id = serializers.UUIDField(read_only=True, allow_null=True)
    total = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "id",
            "status",
            "payment_status",
            "total",
            "customer_id",
            "restaurant_id",
            "assigned_rider_id",
            "items",
            "delivery_lat",
            "delivery_lng",
            "created_at",
            "updated_at",
            "accepted_at",
            "ready_at",
            "picked_up_at",
            "delivered_at",
            "cancelled_at",
        ]

    def get_total(self, obj) -> float:
        return float(obj.total)
