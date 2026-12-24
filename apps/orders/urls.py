from django.urls import path

from apps.orders.views import OrderDetailView, OrderListCreateView, OrderStatusView

urlpatterns = [
    path("orders", OrderListCreateView.as_view(), name="orders_create"),
    path("orders/<uuid:order_id>", OrderDetailView.as_view(), name="order_detail"),
    path(
        "orders/<uuid:order_id>/status",
        OrderStatusView.as_view(),
        name="order_status",
    ),
]
