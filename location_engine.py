"""Distance, coordinate validation and location confidence estimation."""

import math

import config

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def estimate_road_distance_km(straight_km: float, multiplier: float = None) -> float:
    """Estimated road distance = straight-line km x road multiplier."""
    if multiplier is None:
        multiplier = config.ROAD_MULTIPLIER
    return round(straight_km * multiplier, 3)


def estimate_eta_minutes(straight_km: float, speed_kmh: float = None,
                         multiplier: float = None) -> float:
    """Estimated travel time in minutes from straight-line distance.

    Uses a fixed road multiplier and average speed because no live traffic
    data is available offline. Always shown separately from straight-line km.
    """
    if speed_kmh is None:
        speed_kmh = config.AVG_SPEED_KMH
    road_km = estimate_road_distance_km(straight_km, multiplier)
    if speed_kmh <= 0:
        return 0.0
    return round((road_km / speed_kmh) * 60.0, 1)


def validate_coordinates(lat, lon):
    """Return (ok, reason). Checks numeric type, bounds and (0, 0)."""
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return False, "coordinates are not numeric"
    if math.isnan(lat_f) or math.isnan(lon_f) or math.isinf(lat_f) or math.isinf(lon_f):
        return False, "coordinates are not finite"
    if not -90.0 <= lat_f <= 90.0:
        return False, f"latitude {lat_f} out of range -90..90"
    if not -180.0 <= lon_f <= 180.0:
        return False, f"longitude {lon_f} out of range -180..180"
    if abs(lat_f) < 1e-6 and abs(lon_f) < 1e-6:
        return False, "coordinates are (0, 0)"
    return True, "ok"


def in_bengaluru(lat: float, lon: float) -> bool:
    b = config.BENGALURU_BOUNDS
    return b["lat_min"] <= lat <= b["lat_max"] and b["lon_min"] <= lon <= b["lon_max"]


def normalize_confidence(value) -> float:
    """Normalize sensor confidence to 0..1. Values above 1 are treated as percent."""
    try:
        c = float(value)
    except (TypeError, ValueError):
        return 0.0
    if c > 1.0:
        c = c / 100.0
    return max(0.0, min(1.0, c))


def assess_location(lat, lon, sensor_confidence=1.0, last_valid=None) -> dict:
    """Classify how reliable the reported location is.

    Returns a dict with:
        status: HIGH | MEDIUM | LOW_SUSPICIOUS | FALLBACK_LAST_VALID
        lat, lon: usable coordinates (fallback coordinates if applicable)
        reported_lat, reported_lon: coordinates from the SMS
        confidence: normalized sensor confidence (0..1)
        reason: short plain-English explanation
    """
    conf = normalize_confidence(sensor_confidence)
    ok, reason = validate_coordinates(lat, lon)
    if not ok:
        if last_valid is not None:
            return {
                "status": "FALLBACK_LAST_VALID",
                "lat": last_valid[0],
                "lon": last_valid[1],
                "reported_lat": lat,
                "reported_lon": lon,
                "confidence": conf,
                "reason": f"{reason}; using last valid GPS position",
            }
        return {
            "status": "LOW_SUSPICIOUS",
            "lat": 0.0,
            "lon": 0.0,
            "reported_lat": lat,
            "reported_lon": lon,
            "confidence": conf,
            "reason": f"{reason}; no last valid position available",
        }

    lat_f, lon_f = float(lat), float(lon)
    if not in_bengaluru(lat_f, lon_f):
        if last_valid is not None and in_bengaluru(last_valid[0], last_valid[1]):
            return {
                "status": "FALLBACK_LAST_VALID",
                "lat": last_valid[0],
                "lon": last_valid[1],
                "reported_lat": lat_f,
                "reported_lon": lon_f,
                "confidence": conf,
                "reason": "coordinates outside Bengaluru service area; using last valid GPS position",
            }
        return {
            "status": "LOW_SUSPICIOUS",
            "lat": lat_f,
            "lon": lon_f,
            "reported_lat": lat_f,
            "reported_lon": lon_f,
            "confidence": conf,
            "reason": "coordinates outside Bengaluru service area",
        }

    if conf < config.MIN_CONFIDENCE_VERIFICATION:
        return {
            "status": "LOW_SUSPICIOUS",
            "lat": lat_f,
            "lon": lon_f,
            "reported_lat": lat_f,
            "reported_lon": lon_f,
            "confidence": conf,
            "reason": f"sensor confidence {conf:.2f} is below {config.MIN_CONFIDENCE_VERIFICATION}",
        }
    if conf >= 0.7:
        return {
            "status": "HIGH",
            "lat": lat_f,
            "lon": lon_f,
            "reported_lat": lat_f,
            "reported_lon": lon_f,
            "confidence": conf,
            "reason": "valid coordinates in service area with strong GPS confidence",
        }
    return {
        "status": "MEDIUM",
        "lat": lat_f,
        "lon": lon_f,
        "reported_lat": lat_f,
        "reported_lon": lon_f,
        "confidence": conf,
        "reason": "valid coordinates in service area with moderate GPS confidence",
    }
