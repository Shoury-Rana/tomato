"""Serializers for rider location ingestion."""

from rest_framework import serializers


class RiderLocationPingSerializer(serializers.Serializer):
    lat = serializers.FloatField(min_value=-90.0, max_value=90.0)
    lng = serializers.FloatField(min_value=-180.0, max_value=180.0)
