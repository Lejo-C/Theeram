"""Trauma hospital suitability ranking with primary and backup recommendations."""

import location_engine

# Required trauma capability by priority. Level 1 is the highest capability.
REQUIRED_TRAUMA_LEVEL = {
    "CRITICAL": 1,
    "HIGH": 2,
    "MEDIUM": 2,
    "VERIFICATION REQUIRED": 3,
}
CAPABILITY_PENALTY_MIN = 15.0   # per trauma level below the requirement
UNAVAILABLE_PENALTY_MIN = 20.0  # unverified or busy hospital


def _rank_one(row, lat, lon, required_level):
    straight = location_engine.haversine_km(lat, lon, row["lat"], row["lon"])
    road = location_engine.estimate_road_distance_km(straight)
    eta = location_engine.estimate_eta_minutes(straight)
    level = int(row["trauma_level"] or 3)
    capability_gap = max(0, level - required_level)
    availability = row["hospital_availability"] or "UNKNOWN"
    verified = bool(row["verified"]) if row["verified"] is not None else False
    available = availability == "AVAILABLE" and verified
    score = (
        eta
        + capability_gap * CAPABILITY_PENALTY_MIN
        + (0.0 if available else UNAVAILABLE_PENALTY_MIN)
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "phone": row["phone"],
        "lat": row["lat"],
        "lon": row["lon"],
        "trauma_level": level,
        "straight_km": round(straight, 3),
        "road_km": road,
        "eta_min": eta,
        "availability_status": availability,
        "availability_verified": verified,
        "meets_trauma_requirement": capability_gap == 0,
        "score": round(score, 3),
    }


def select_hospital(conn, lat, lon, priority="HIGH", exclude_ids=None, max_results=3):
    """Rank hospitals and return a primary plus an alternative backup.

    Score = estimated ETA + capability penalty for a lower trauma level than
    the priority requires + penalty when availability is unverified.
    """
    exclude = set(exclude_ids or [])
    required_level = REQUIRED_TRAUMA_LEVEL.get(str(priority).upper(), 2)
    rows = conn.execute(
        """
        SELECT e.id, e.name, e.lat, e.lon, e.phone, e.trauma_level,
               h.status AS hospital_availability, h.verified
        FROM ems e
        LEFT JOIN hospital_status h ON h.ems_id = e.id
        WHERE e.kind = 'hospital'
        ORDER BY e.id
        """
    ).fetchall()

    ranked = [
        _rank_one(r, lat, lon, required_level)
        for r in rows
        if r["id"] not in exclude and (r["hospital_availability"] or "") != "CLOSED"
    ]
    ranked.sort(key=lambda c: (c["score"], c["straight_km"], c["id"]))
    if max_results and len(ranked) > max_results:
        top = ranked[:max_results]
    else:
        top = ranked

    primary = top[0] if top else None
    backup = top[1] if len(top) > 1 else None
    return {
        "primary": primary,
        "backup": backup,
        "candidates": top,
        "required_trauma_level": required_level,
    }
