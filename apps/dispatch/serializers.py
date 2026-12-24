from rest_framework import serializers


class RiderOfferItemSerializer(serializers.Serializer):
    offer_id = serializers.UUIDField()
    order_id = serializers.UUIDField()


class RiderOffersResponseSerializer(serializers.Serializer):
    offers = RiderOfferItemSerializer(many=True)
