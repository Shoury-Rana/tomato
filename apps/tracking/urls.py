from django.urls import path

from apps.tracking.views import RiderLocationView, order_track_sse_view

urlpatterns = [
    path(
        "riders/<uuid:rider_id>/location",
        RiderLocationView.as_view(),
        name="rider_location",
    ),
    path(
        "orders/<uuid:order_id>/track",
        order_track_sse_view,
        name="order_track_sse",
    ),
]
