"""Local analytics: contact reliability, response times and coverage gaps.

All metrics come only from local SQLite data and the Haversine formula.
"""

import statistics

import config
import db as dbmod
import location_engine


# ---------------------------------------------------------------------------
# Contact reliability scoring
# ---------------------------------------------------------------------------
def ensure_contact(conn, phone):
    conn.execute(
        "INSERT OR IGNORE INTO contact_stats (phone, updated_at) VALUES (?, ?)",
        (phone, dbmod.utc_now()),
    )


def compute_reliability(total_sent, total_acked, avg_ack_seconds,
                        total_missed, total_delivery_failed):
    """Return 0..100 score from ACK rate, reachability, speed and miss rate."""
    if not total_sent:
        return 0.0
    ack_rate = total_acked / total_sent
    reachability = max(0.0, 1.0 - (total_delivery_failed / total_sent))
    miss_rate = max(0.0, 1.0 - (total_missed / total_sent))
    if total_acked > 0:
        speed_score = max(0.0, 1.0 - (avg_ack_seconds / 300.0))
    else:
        speed_score = 0.0
    score = 100.0 * (
        0.55 * ack_rate + 0.20 * reachability + 0.10 * miss_rate + 0.15 * speed_score
    )
    return round(max(0.0, min(100.0, score)), 1)


def _refresh_score(conn, phone):
    row = conn.execute(
        "SELECT total_sent, total_acked, avg_ack_seconds, total_missed, "
        "total_delivery_failed FROM contact_stats WHERE phone = ?",
        (phone,),
    ).fetchone()
    if row is None:
        return
    score = compute_reliability(
        row["total_sent"], row["total_acked"], row["avg_ack_seconds"],
        row["total_missed"], row["total_delivery_failed"],
    )
    conn.execute(
        "UPDATE contact_stats SET reliability_score = ?, updated_at = ? WHERE phone = ?",
        (score, dbmod.utc_now(), phone),
    )


def record_notification_sent(conn, phone):
    ensure_contact(conn, phone)
    conn.execute(
        "UPDATE contact_stats SET total_sent = total_sent + 1, updated_at = ? WHERE phone = ?",
        (dbmod.utc_now(), phone),
    )
    _refresh_score(conn, phone)


def record_ack(conn, phone, ack_seconds):
    ensure_contact(conn, phone)
    row = conn.execute(
        "SELECT total_acked, avg_ack_seconds FROM contact_stats WHERE phone = ?", (phone,)
    ).fetchone()
    n = int(row["total_acked"]) + 1
    old_avg = float(row["avg_ack_seconds"] or 0.0)
    new_avg = ((old_avg * (n - 1)) + max(0.0, float(ack_seconds))) / n
    conn.execute(
        "UPDATE contact_stats SET total_acked = ?, avg_ack_seconds = ?, last_ack_at = ?, "
        "updated_at = ? WHERE phone = ?",
        (n, round(new_avg, 2), dbmod.utc_now(), dbmod.utc_now(), phone),
    )
    _refresh_score(conn, phone)


def record_missed(conn, phone):
    ensure_contact(conn, phone)
    conn.execute(
        "UPDATE contact_stats SET total_missed = total_missed + 1, updated_at = ? WHERE phone = ?",
        (dbmod.utc_now(), phone),
    )
    _refresh_score(conn, phone)


def record_delivery_failed(conn, phone):
    ensure_contact(conn, phone)
    conn.execute(
        "UPDATE contact_stats SET total_delivery_failed = total_delivery_failed + 1, "
        "updated_at = ? WHERE phone = ?",
        (dbmod.utc_now(), phone),
    )
    _refresh_score(conn, phone)


def contact_reliability_report(conn):
    rows = conn.execute(
        "SELECT phone, total_sent, total_acked, avg_ack_seconds, reliability_score, "
        "total_missed, total_delivery_failed, last_ack_at FROM contact_stats "
        "ORDER BY reliability_score DESC, phone"
    ).fetchall()
    result = []
    for r in rows:
        ack_rate = (r["total_acked"] / r["total_sent"]) if r["total_sent"] else 0.0
        result.append({
            "phone": r["phone"],
            "total_sent": r["total_sent"],
            "total_acked": r["total_acked"],
            "ack_rate": round(ack_rate, 3),
            "avg_ack_seconds": round(float(r["avg_ack_seconds"] or 0.0), 2),
            "total_missed": r["total_missed"],
            "total_delivery_failed": r["total_delivery_failed"],
            "reliability_score": r["reliability_score"],
            "last_ack_at": r["last_ack_at"],
        })
    return result


# ---------------------------------------------------------------------------
# Response-time metrics
# ---------------------------------------------------------------------------
def _seconds_between(conn, incident_id, start_type, end_type):
    rows = conn.execute(
        "SELECT event_type, timestamp FROM event_logs WHERE incident_id = ? "
        "AND event_type IN (?, ?) ORDER BY id",
        (incident_id, start_type, end_type),
    ).fetchall()
    start = None
    for r in rows:
        if r["event_type"] == start_type and start is None:
            start = dbmod.parse_iso(r["timestamp"])
        elif r["event_type"] == end_type and start is not None:
            end = dbmod.parse_iso(r["timestamp"])
            if end is not None:
                return max(0.0, (end - start).total_seconds())
    return None


def response_time_metrics(conn):
    incidents = conn.execute(
        "SELECT incident_id, priority, state, created_at FROM incidents"
    ).fetchall()
    ack_times, enroute_times, arrived_times = [], [], []
    state_counts = {}
    priority_counts = {}
    escalated = 0
    for inc in incidents:
        iid = inc["incident_id"]
        state_counts[inc["state"]] = state_counts.get(inc["state"], 0) + 1
        priority_counts[inc["priority"]] = priority_counts.get(inc["priority"], 0) + 1
        ev = conn.execute(
            "SELECT COUNT(*) FROM event_logs WHERE incident_id = ? AND event_type = 'ESCALATED'",
            (iid,),
        ).fetchone()[0]
        if ev:
            escalated += 1
        t_ack = _seconds_between(conn, iid, "ALERT_RECEIVED", "EMS_ACKNOWLEDGED")
        if t_ack is not None:
            ack_times.append(t_ack)
        t_enroute = _seconds_between(conn, iid, "EMS_ACKNOWLEDGED", "ENROUTE")
        if t_enroute is not None:
            enroute_times.append(t_enroute)
        t_arrived = _seconds_between(conn, iid, "ALERT_RECEIVED", "ARRIVED")
        if t_arrived is not None:
            arrived_times.append(t_arrived)

    def avg(values):
        return round(statistics.mean(values), 1) if values else None

    total = len(incidents)
    return {
        "total_incidents": total,
        "escalated_incidents": escalated,
        "escalation_rate": round(escalated / total, 3) if total else 0.0,
        "state_counts": state_counts,
        "priority_counts": priority_counts,
        "avg_time_to_ack_seconds": avg(ack_times),
        "avg_time_ack_to_enroute_seconds": avg(enroute_times),
        "avg_time_to_arrived_seconds": avg(arrived_times),
        "sample_counts": {
            "ack": len(ack_times),
            "enroute": len(enroute_times),
            "arrived": len(arrived_times),
        },
    }


# ---------------------------------------------------------------------------
# Rural / zone emergency coverage gap analysis
# ---------------------------------------------------------------------------
def coverage_gap_report(conn, lat_step=0.05, lon_step=0.05,
                        ambulance_gap_km=8.0, trauma_gap_km=12.0):
    """Grid analysis of Bengaluru for distant ambulances and trauma hospitals.

    A cell is flagged when the nearest ambulance is farther than
    ambulance_gap_km or the nearest level 1-2 trauma hospital is farther than
    trauma_gap_km. Incident history adds weight to gaps where crashes happened.
    """
    facilities = conn.execute(
        """
        SELECT e.id, e.name, e.kind, e.lat, e.lon, e.trauma_level,
               s.status AS ambulance_status
        FROM ems e
        LEFT JOIN ambulance_status s ON s.ems_id = e.id AND e.kind = 'ambulance'
        """
    ).fetchall()
    ambulances = [f for f in facilities if f["kind"] == "ambulance"]
    trauma_hospitals = [
        f for f in facilities if f["kind"] == "hospital" and int(f["trauma_level"] or 3) <= 2
    ]
    incident_points = conn.execute("SELECT lat, lon, priority, state FROM incidents").fetchall()

    bounds = config.BENGALURU_BOUNDS
    lat = bounds["lat_min"]
    zones = []
    while lat <= bounds["lat_max"] + 1e-9:
        lon = bounds["lon_min"]
        while lon <= bounds["lon_max"] + 1e-9:
            nearest_amb = None
            nearest_amb_km = None
            for a in ambulances:
                d = location_engine.haversine_km(lat, lon, a["lat"], a["lon"])
                if nearest_amb_km is None or d < nearest_amb_km:
                    nearest_amb_km = d
                    nearest_amb = a
            nearest_trauma = None
            nearest_trauma_km = None
            for h in trauma_hospitals:
                d = location_engine.haversine_km(lat, lon, h["lat"], h["lon"])
                if nearest_trauma_km is None or d < nearest_trauma_km:
                    nearest_trauma_km = d
                    nearest_trauma = h
            incident_count = 0
            for p in incident_points:
                if location_engine.haversine_km(lat, lon, p["lat"], p["lon"]) <= 5.0:
                    incident_count += 1

            flags = []
            risk = 0.0
            if nearest_amb_km is None or nearest_amb_km > ambulance_gap_km:
                flags.append("AMBULANCE_GAP")
                risk += 1.0
            if nearest_trauma_km is None or nearest_trauma_km > trauma_gap_km:
                flags.append("TRAUMA_GAP")
                risk += 1.0
            if flags:
                risk += min(1.0, incident_count * 0.25)
                if nearest_amb_km is not None:
                    risk += min(1.0, max(0.0, nearest_amb_km - ambulance_gap_km) / 15.0)
                if nearest_trauma_km is not None:
                    risk += min(1.0, max(0.0, nearest_trauma_km - trauma_gap_km) / 15.0)
                zones.append({
                    "zone_lat": round(lat, 3),
                    "zone_lon": round(lon, 3),
                    "flags": flags,
                    "risk_score": round(risk, 2),
                    "nearest_ambulance": nearest_amb["name"] if nearest_amb else None,
                    "nearest_ambulance_km": round(nearest_amb_km, 2) if nearest_amb_km is not None else None,
                    "nearest_trauma_hospital": nearest_trauma["name"] if nearest_trauma else None,
                    "nearest_trauma_hospital_km": round(nearest_trauma_km, 2) if nearest_trauma_km is not None else None,
                    "incidents_within_5km": incident_count,
                })
            lon += lon_step
        lat += lat_step

    zones.sort(key=lambda z: (-z["risk_score"], -(z["nearest_ambulance_km"] or 0)))
    facilities_count = {
        "ambulances": len(ambulances),
        "trauma_hospitals_level_1_2": len(trauma_hospitals),
        "hospitals_total": len(facilities) - len(ambulances),
    }
    return {
        "summary": {
            "grid_step_deg": lat_step,
            "ambulance_gap_threshold_km": ambulance_gap_km,
            "trauma_gap_threshold_km": trauma_gap_km,
            "gap_zone_count": len(zones),
            "ambulance_gap_zones": sum(1 for z in zones if "AMBULANCE_GAP" in z["flags"]),
            "trauma_gap_zones": sum(1 for z in zones if "TRAUMA_GAP" in z["flags"]),
            "facilities": facilities_count,
        },
        "zones": zones,
    }
