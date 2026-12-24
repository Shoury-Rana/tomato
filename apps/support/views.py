"""AI Support endpoint backed by real order data and tool calls."""

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import UserRole
from apps.common.exceptions import error_response
from apps.orders.models import Order
from apps.support.llm import answer_support_question
from apps.support.serializers import (
    SupportAskRequestSerializer,
    SupportAskResponseSerializer,
)


class SupportAskView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Ask AI support about an order (tool-grounded)",
        request=SupportAskRequestSerializer,
        responses={200: SupportAskResponseSerializer, 403: dict, 404: dict},
    )
    def post(self, request):
        serializer = SupportAskRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order_id = serializer.validated_data["order_id"]
        question = serializer.validated_data["question"]

        order = (
            Order.objects.select_related("customer", "restaurant", "assigned_rider")
            .filter(id=order_id)
            .first()
        )
        if not order:
            return error_response(
                code="NOT_FOUND",
                message="Order not found.",
                http_status=status.HTTP_404_NOT_FOUND,
            )

        if request.user.role != UserRole.ADMIN and (
            request.user.role != UserRole.CUSTOMER
            or order.customer.user_id != request.user.id
        ):
            return error_response(
                code="FORBIDDEN",
                message="You are not authorized to ask support about this order.",
                http_status=status.HTTP_403_FORBIDDEN,
            )

        result = answer_support_question(order, question)
        return Response(result, status=status.HTTP_200_OK)
