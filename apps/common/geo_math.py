"""Geospatial math helpers."""

import math

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)

    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def estimate_travel_minutes(
    distance_km: float,
    road_factor: float = 1.3,
    avg_speed_kmh: float = 25.0,
) -> float:
    if distance_km <= 0:
        return 1.0
    effective_km = distance_km * road_factor
    return max(1.0, (effective_km / avg_speed_kmh) * 60.0)
