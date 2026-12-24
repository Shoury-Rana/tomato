from django.urls import path

from apps.dispatch.views import AcceptOfferView, RiderOffersView

urlpatterns = [
    path(
        "riders/<uuid:rider_id>/offers",
        RiderOffersView.as_view(),
        name="rider_offers",
    ),
    path(
        "riders/<uuid:rider_id>/offers/<uuid:offer_id>/accept",
        AcceptOfferView.as_view(),
        name="accept_offer",
    ),
]
