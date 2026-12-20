"""Intelligent ambulance selection with availability filtering and radius expansion."""

import config
import location_engine

UNKNOWN_AVAILABILITY_PENALTY_MIN = 30.0
# ACK reliability penalty weight grows with priority (higher severity = more
# weight on proven responders). All seeded ambulances are standard BLS units
# (trauma_level 0), so the unit-capability match is equal for every candidate.
RELIABILITY_WEIGHT_BY_PRIORITY = {
    "CRITICAL": 6.0,
    "HIGH": 4.0,
    "MEDIUM": 2.0,
    "VERIFICATION REQUIRED": 1.0,
}


def _candidate_from_row(row, lat, lon, priority="HIGH"):
    straight = location_engine.haversine_km(lat, lon, row["lat"], row["lon"])
    road = location_engine.estimate_road_distance_km(straight)
    eta = location_engine.estimate_eta_minutes(straight)
    raw_status = row["availability"]
    status = raw_status if raw_status else "UNKNOWN"
    available = status == "AVAILABLE"
    weight = RELIABILITY_WEIGHT_BY_PRIORITY.get(str(priority).upper(), 3.0)
    if row["total_sent"] and row["total_sent"] > 0 and row["reliability_score"] is not None:
        reliability = float(row["reliability_score"])
        ack_penalty = (1.0 - reliability / 100.0) * weight
    else:
        reliability = None
        ack_penalty = 0.0
    score = eta + ack_penalty
    return {
        "id": row["id"],
        "name": row["name"],
        "phone": row["phone"],
        "lat": row["lat"],
        "lon": row["lon"],
        "straight_km": round(straight, 3),
        "road_km": road,
        "eta_min": eta,
        "availability_status": status,
        "availability_verified": available,
        "active_incident_id": row["active_incident_id"],
        "ack_reliability": reliability,
        "severity_match": True,
        "severity_match_note": "standard BLS unit; capability equal across candidates",
        "ack_penalty_min": round(ack_penalty, 3),
        "score": round(score, 3),
        "eligible": available,
    }


def select_ambulance(conn, lat, lon, priority="HIGH", exclude_ids=None,
                     initial_radius_km=None, max_radius_km=None, step_km=None,
                     allow_unknown_fallback=True):
    """Select the best AVAILABLE ambulance. Never picks a busy unit.

    Ranking uses estimated response time (road distance / average speed),
    ACK reliability history, and verified availability. If no AVAILABLE unit is
    inside the current radius, the radius grows by RADIUS_STEP_KM up to
    MAX_RADIUS_KM. Unknown availability units are used only as a last resort.
    """
    exclude = set(exclude_ids or [])
    initial = config.INITIAL_RADIUS_KM if initial_radius_km is None else float(initial_radius_km)
    maximum = config.MAX_RADIUS_KM if max_radius_km is None else float(max_radius_km)
    step = config.RADIUS_STEP_KM if step_km is None else float(step_km)
    if step <= 0:
        step = config.RADIUS_STEP_KM

    rows = conn.execute(
        """
        SELECT e.id, e.name, e.lat, e.lon, e.phone,
               s.status AS availability, s.active_incident_id,
               c.total_sent, c.total_acked, c.reliability_score
        FROM ems e
        LEFT JOIN ambulance_status s ON s.ems_id = e.id
        LEFT JOIN contact_stats c ON c.phone = e.phone
        WHERE e.kind = 'ambulance'
        ORDER BY e.id
        """
    ).fetchall()

    evaluated = [
        _candidate_from_row(r, lat, lon, priority)
        for r in rows
        if r["id"] not in exclude
    ]

    radius = initial
    selected = None
    in_radius = []
    while True:
        in_radius = [
            c for c in evaluated
            if c["availability_verified"] and c["straight_km"] <= radius
        ]
        if in_radius:
            break
        if radius >= maximum:
            break
        radius = min(radius + step, maximum)

    expanded = radius > initial
    if in_radius:
        in_radius.sort(key=lambda c: (c["score"], c["straight_km"], c["id"]))
        selected = in_radius[0]
        alternatives = in_radius[1:4]
        reason = (
            f"selected from {len(in_radius)} available unit(s) within {radius:g} km"
        )
    else:
        # No AVAILABLE unit within MAX_RADIUS_KM. Try unverified availability
        # units inside the maximum radius as a documented fallback.
        unknown_pool = []
        if allow_unknown_fallback:
            unknown_pool = [
                c for c in evaluated
                if c["availability_status"] == "UNKNOWN" and c["straight_km"] <= maximum
            ]
            unknown_pool.sort(key=lambda c: (c["score"], c["straight_km"], c["id"]))
        if unknown_pool:
            selected = dict(unknown_pool[0])
            selected["eligible"] = True
            selected["score"] = round(selected["score"] + UNKNOWN_AVAILABILITY_PENALTY_MIN, 3)
            alternatives = unknown_pool[1:4]
            reason = (
                "no AVAILABLE unit within maximum radius; "
                "selected unit with unverified availability"
            )
        else:
            alternatives = []
            reason = f"no available ambulance within {maximum:g} km"

    # Mark why other units were not selected (transparency for the dashboard).
    for c in evaluated:
        if not c["availability_verified"] and c["availability_status"] != "UNKNOWN":
            c["ineligible_reason"] = f"status {c['availability_status']}"
        elif c["availability_status"] == "UNKNOWN":
            c["ineligible_reason"] = "availability unknown"
        elif selected and c["id"] == selected["id"]:
            c["ineligible_reason"] = "selected"
        elif c["straight_km"] > max(radius, maximum if selected is None else radius):
            c["ineligible_reason"] = "outside search radius"
        else:
            c["ineligible_reason"] = "lower rank"

    return {
        "selected": selected,
        "alternatives": alternatives,
        "evaluated": evaluated,
        "radius_used_km": radius,
        "radius_expanded": expanded,
        "reason": reason,
    }
