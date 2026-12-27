
import time

from redis.asyncio import Redis


GEO_KEY = "riders:locations"
LAST_SEEN_PREFIX = "rider:last_seen:"
OFFLINE_AFTER_SECONDS = 60


async def update_rider_location(
    redis: Redis,
    rider_id: str,
    lat: float,
    lng: float,
):
    now = int(time.time())

    # Redis GEO expects longitude first, followed by latitude.
    await redis.geoadd(
        GEO_KEY,
        [lng, lat, rider_id],
    )

    # Store heartbeat as an integer Unix timestamp.
    await redis.set(
        f"{LAST_SEEN_PREFIX}{rider_id}",
        str(now),
        ex=OFFLINE_AFTER_SECONDS * 2,
    )

    return {
        "rider_id": rider_id,
        "lat": lat,
        "lng": lng,
        "last_seen": now,
    }


async def get_rider_location(
    redis: Redis,
    rider_id: str,
):
    coordinates = await redis.geopos(GEO_KEY, rider_id)

    if not coordinates or coordinates[0] is None:
        return None

    lng, lat = coordinates[0]

    last_seen = await redis.get(
        f"{LAST_SEEN_PREFIX}{rider_id}"
    )

    if last_seen is None:
        return None

    age = time.time() - float(last_seen)

    if age >= OFFLINE_AFTER_SECONDS:
        return None

    return {
        "rider_id": rider_id,
        "lat": float(lat),
        "lng": float(lng),
        "last_seen": float(last_seen),
        "online": True,
    }


async def find_nearby_riders(
    redis: Redis,
    lat: float,
    lng: float,
    radius_km: float = 5,
):
    results = await redis.geosearch(
        GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        withcoord=True,
        withdist=True,
        sort="ASC",
    )

    nearby = []

    for rider_id, distance, coordinates in results:

        last_seen = await redis.get(
            f"{LAST_SEEN_PREFIX}{rider_id}"
        )

        if last_seen is None:
            continue

        age = time.time() - float(last_seen)

        # Ignore offline riders.
        if age >= OFFLINE_AFTER_SECONDS:
            continue

        rider_lng, rider_lat = coordinates

        nearby.append({
            "rider_id": rider_id,
            "lat": float(rider_lat),
            "lng": float(rider_lng),
            "distance_km": float(distance),
            "last_seen": float(last_seen),
            "online": True,
        })

    return nearby
