"""Dynamic ETA calculation from rider, restaurant, and customer coordinates."""

from django.conf import settings
from django.utils import timezone

from apps.common.geo_math import estimate_travel_minutes, haversine_km


def compute_order_eta(order, rider_location: dict | None = None) -> dict:
    """Compute remaining ETA (in minutes & seconds) for an order.

    Two-leg model:
    - Before PICKED_UP: rider -> restaurant + remaining prep + restaurant -> customer
    - After PICKED_UP: rider -> customer
    - Terminal statuses (DELIVERED/CANCELLED): 0
    """
    status = order.status
    if status in {"DELIVERED", "CANCELLED"}:
        return {
            "eta_minutes": 0,
            "eta_seconds": 0,
            "distance_km": 0.0,
            "basis": "terminal",
        }

    road_factor = float(settings.ETA_ROAD_FACTOR)
    avg_speed = float(settings.ETA_AVG_SPEED_KMH)
    rest_lat = order.restaurant.lat
    rest_lng = order.restaurant.lng
    cust_lat = order.delivery_lat
    cust_lng = order.delivery_lng

    leg_rest_to_cust_km = haversine_km(rest_lat, rest_lng, cust_lat, cust_lng)
    leg_rest_to_cust_min = estimate_travel_minutes(
        leg_rest_to_cust_km, road_factor=road_factor, avg_speed_kmh=avg_speed
    )

    if status == "PICKED_UP":
        if rider_location:
            dist_km = haversine_km(
                rider_location["lat"], rider_location["lng"], cust_lat, cust_lng
            )
            minutes = estimate_travel_minutes(
                dist_km, road_factor=road_factor, avg_speed_kmh=avg_speed
            )
            basis = "rider_to_customer"
        else:
            dist_km = leg_rest_to_cust_km
            minutes = leg_rest_to_cust_min
            basis = "restaurant_to_customer_fallback"
    else:
        # Remaining restaurant prep time
        prep_minutes = float(order.restaurant.avg_prep_minutes)
        if status == "READY":
            prep_minutes = 0.0
        elif status == "ACCEPTED" and order.accepted_at:
            elapsed = (timezone.now() - order.accepted_at).total_seconds() / 60.0
            prep_minutes = max(0.0, prep_minutes - elapsed)

        if rider_location:
            to_rest_km = haversine_km(
                rider_location["lat"], rider_location["lng"], rest_lat, rest_lng
            )
            to_rest_min = estimate_travel_minutes(
                to_rest_km, road_factor=road_factor, avg_speed_kmh=avg_speed
            )
            dist_km = to_rest_km + leg_rest_to_cust_km
            minutes = max(to_rest_min, prep_minutes) + leg_rest_to_cust_min
            basis = "rider_to_restaurant_to_customer"
        else:
            dist_km = leg_rest_to_cust_km
            minutes = prep_minutes + leg_rest_to_cust_min
            basis = "prep_plus_delivery_estimate"

    eta_seconds = max(60, int(round(minutes * 60)))
    return {
        "eta_minutes": round(minutes, 1),
        "eta_seconds": eta_seconds,
        "distance_km": round(dist_km, 2),
        "basis": basis,
    }
