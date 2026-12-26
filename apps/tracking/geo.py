"""Redis GEO store for rider locations and 60s heartbeat offline detection."""

import json
import logging
import threading
import time
from typing import TypedDict

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

RIDERS_GEO_KEY = "riders:geo"
RIDER_HB_PREFIX = "rider:hb:"

_client_lock = threading.Lock()
_redis_client: redis.Redis | None = None


class RiderLocation(TypedDict):
    rider_id: str
    lat: float
    lng: float
    updated_at: float


class NearbyRider(TypedDict):
    rider_id: str
    distance_km: float
    lat: float
    lng: float
    updated_at: float


def get_redis_client() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        with _client_lock:
            if _redis_client is None:
                _redis_client = redis.from_url(
                    settings.REDIS_URL,
                    decode_responses=True,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                )
    return _redis_client


def _hb_key(rider_id: str) -> str:
    return f"{RIDER_HB_PREFIX}{rider_id}"


def update_rider_location(rider_id: str, lat: float, lng: float) -> RiderLocation:
    """Write rider coordinates into Redis GEO and refresh heartbeat TTL."""
    client = get_redis_client()
    now_ts = time.time()
    ttl = int(settings.RIDER_HEARTBEAT_TTL_SECONDS)
    payload: RiderLocation = {
        "rider_id": str(rider_id),
        "lat": float(lat),
        "lng": float(lng),
        "updated_at": now_ts,
    }
    pipe = client.pipeline(transaction=False)
    # Redis GEO uses (longitude, latitude)
    pipe.geoadd(RIDERS_GEO_KEY, (float(lng), float(lat), str(rider_id)))
    pipe.set(_hb_key(str(rider_id)), json.dumps(payload), ex=ttl)
    pipe.execute()
    return payload


def update_rider_locations_batch(
    entries: list[tuple[str, float, float]],
) -> list[RiderLocation]:
    """Write multiple rider coordinates and heartbeats in a single Redis pipeline."""
    if not entries:
        return []
    client = get_redis_client()
    now_ts = time.time()
    ttl = int(settings.RIDER_HEARTBEAT_TTL_SECONDS)
    payloads: list[RiderLocation] = []
    pipe = client.pipeline(transaction=False)
    for rider_id, lat, lng in entries:
        rid = str(rider_id)
        payload: RiderLocation = {
            "rider_id": rid,
            "lat": float(lat),
            "lng": float(lng),
            "updated_at": now_ts,
        }
        payloads.append(payload)
        # Redis GEO uses (longitude, latitude)
        pipe.geoadd(RIDERS_GEO_KEY, (float(lng), float(lat), rid))
        pipe.set(_hb_key(rid), json.dumps(payload), ex=ttl)
    pipe.execute()
    return payloads


def get_rider_location(rider_id: str) -> RiderLocation | None:
    """Return latest rider location if online (heartbeat present), else None."""
    client = get_redis_client()
    raw = client.get(_hb_key(str(rider_id)))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def find_nearest_online_riders(
    lat: float,
    lng: float,
    radius_km: float,
    limit: int = 25,
    exclude_ids: set[str] | None = None,
) -> list[NearbyRider]:
    """Query Redis GEO sorted by distance, excluding riders silent past heartbeat TTL.

    Stale riders missing their heartbeat key are lazily evicted from the GEO set.
    """
    client = get_redis_client()
    exclude = exclude_ids or set()
    raw_results = client.geosearch(
        RIDERS_GEO_KEY,
        longitude=float(lng),
        latitude=float(lat),
        radius=float(radius_km),
        unit="km",
        sort="ASC",
        count=limit + len(exclude),
        withdist=True,
    )
    if not raw_results:
        return []

    candidate_ids = [str(item[0]) for item in raw_results]
    hb_values = client.mget([_hb_key(rid) for rid in candidate_ids])

    online: list[NearbyRider] = []
    stale_ids: list[str] = []

    for (rid_raw, dist_raw), hb_raw in zip(raw_results, hb_values):
        rid = str(rid_raw)
        if not hb_raw:
            stale_ids.append(rid)
            continue
        if rid in exclude:
            continue
        try:
            hb = json.loads(hb_raw)
        except json.JSONDecodeError:
            stale_ids.append(rid)
            continue
        online.append(
            {
                "rider_id": rid,
                "distance_km": float(dist_raw),
                "lat": float(hb["lat"]),
                "lng": float(hb["lng"]),
                "updated_at": float(hb["updated_at"]),
            }
        )
        if len(online) >= limit:
            break

    if stale_ids:
        try:
            client.zrem(RIDERS_GEO_KEY, *stale_ids)
        except Exception:
            logger.warning("Failed to evict stale riders from GEO set: %s", stale_ids)

    return online


def remove_rider_location(rider_id: str) -> None:
    """Remove a rider from GEO index and clear heartbeat (useful in tests)."""
    client = get_redis_client()
    pipe = client.pipeline(transaction=False)
    pipe.zrem(RIDERS_GEO_KEY, str(rider_id))
    pipe.delete(_hb_key(str(rider_id)))
    pipe.execute()