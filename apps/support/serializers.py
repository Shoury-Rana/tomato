from rest_framework import serializers


class SupportAskRequestSerializer(serializers.Serializer):
    order_id = serializers.UUIDField()
    question = serializers.CharField(min_length=1, max_length=1000)


class SupportAskResponseSerializer(serializers.Serializer):
    order_id = serializers.UUIDField()
    status = serializers.CharField()
    answer = serializers.CharField()
    delay_reason = serializers.DictField()
    tool_calls = serializers.ListField(child=serializers.DictField())
    mode = serializers.CharField()
