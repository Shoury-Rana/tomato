from decimal import Decimal

from rest_framework import serializers


class PaymentWebhookDataSerializer(serializers.Serializer):
    order_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.00"))


class PaymentWebhookSerializer(serializers.Serializer):
    id = serializers.CharField(max_length=255)
    type = serializers.CharField(max_length=100)
    data = PaymentWebhookDataSerializer()
