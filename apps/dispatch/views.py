"""Rider offer listing and atomic acceptance views."""

from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Rider, UserRole
from apps.common.exceptions import error_response
from apps.dispatch.models import DispatchOffer, OfferStatus
from apps.dispatch.serializers import RiderOffersResponseSerializer
from apps.dispatch.services import accept_offer


class RiderOffersView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Fetch active pending offers for a rider",
        responses={200: RiderOffersResponseSerializer, 403: dict, 404: dict},
    )
    def get(self, request, rider_id):
        rider = Rider.objects.filter(id=rider_id).first()
        if not rider:
            return error_response(
                code="NOT_FOUND",
                message="Rider not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if request.user.role != UserRole.ADMIN and rider.user_id != request.user.id:
            return error_response(
                code="FORBIDDEN",
                message="You can only view your own offers.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        now = timezone.now()
        offers = DispatchOffer.objects.filter(
            rider=rider,
            status=OfferStatus.PENDING,
            expires_at__gt=now,
        ).order_by("created_at")

        return Response(
            {
                "offers": [
                    {
                        "offer_id": str(o.id),
                        "order_id": str(o.order_id),
                    }
                    for o in offers
                ]
            },
            status=status.HTTP_200_OK,
        )


class AcceptOfferView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Accept a dispatch offer (concurrency-safe)",
        request=None,
        responses={200: dict, 403: dict, 404: dict, 409: dict},
    )
    def post(self, request, rider_id, offer_id):
        rider = Rider.objects.filter(id=rider_id).first()
        if not rider:
            return error_response(
                code="NOT_FOUND",
                message="Rider not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )
        if request.user.role != UserRole.ADMIN and rider.user_id != request.user.id:
            return error_response(
                code="FORBIDDEN",
                message="You can only accept your own offers.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        offer, order = accept_offer(rider_id, offer_id, actor_user=request.user)
        return Response(
            {
                "offer_id": str(offer.id),
                "order_id": str(order.id),
                "rider_id": str(rider.id),
                "status": order.status,
                "offer_status": offer.status,
            },
            status=status.HTTP_200_OK,
        )
