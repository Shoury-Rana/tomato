"""Serializers for auth and eval actor seeding."""

from rest_framework import serializers


class NearLocationSerializer(serializers.Serializer):
    lat = serializers.FloatField(min_value=-90.0, max_value=90.0)
    lng = serializers.FloatField(min_value=-180.0, max_value=180.0)


class EvalActorsRequestSerializer(serializers.Serializer):
    riders = serializers.IntegerField(min_value=0, max_value=500, default=0)
    restaurants = serializers.IntegerField(min_value=0, max_value=100, default=0)
    customers = serializers.IntegerField(min_value=0, max_value=500, default=0)
    near = NearLocationSerializer()
    rider_capacity = serializers.IntegerField(min_value=1, max_value=20, default=2)


class EvalRiderResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    token = serializers.CharField()
    capacity = serializers.IntegerField()


class EvalActorTokenResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    token = serializers.CharField()


class EvalActorsResponseSerializer(serializers.Serializer):
    riders = EvalRiderResponseSerializer(many=True)
    restaurants = EvalActorTokenResponseSerializer(many=True)
    customers = EvalActorTokenResponseSerializer(many=True)
