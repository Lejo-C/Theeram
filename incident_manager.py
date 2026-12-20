"""Incident lifecycle state machine, duplicate detection and victim tracking."""

import hashlib

import config
import db as dbmod
import location_engine
from db import log_event, utc_now

ACTIVE_EXCLUDED_STATE = "INCIDENT_CLOSED"

VICTIM_STATUS_BY_STATE = {
    "ALERT_RECEIVED": "ALERTED",
    "EMS_NOTIFIED": "ALERTED",
    "EMS_ACKNOWLEDGED": "ACKNOWLEDGED",
    "ENROUTE": "RESCUE_ENROUTE",
    "ARRIVED": "RESCUED",
    "INCIDENT_CLOSED": "CLOSED",
}


def message_fingerprint(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _within_window(ts, now_dt, seconds) -> bool:
    parsed = dbmod.parse_iso(ts)
    if parsed is None:
        return False
    return abs((now_dt - parsed).total_seconds()) <= seconds


class IncidentManager:
    def __init__(self, db_path=None):
        self.db_path = db_path

    # ------------------------------------------------------------------
    # Rejected / malformed messages
    # ------------------------------------------------------------------
    def record_rejected(self, raw, reason, sender=None) -> int:
        """Log a malformed SMS to rejected_messages and event_logs. Returns id."""
        now = utc_now()
        with dbmod.write_conn(self.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO rejected_messages (raw_message, reason, received_at) VALUES (?, ?, ?)",
                (raw, reason, now),
            )
            rejected_id = cur.lastrowid
            log_event(
                conn, None, "REJECTED_SMS",
                f"Rejected SMS from {sender or 'UNKNOWN'}: {reason} | raw={raw!r}",
                direction="IN", status="REJECTED", timestamp=now,
            )
            conn.execute(
                "INSERT INTO incoming_sms (raw_message, sender, fingerprint, incident_id, result, received_at) "
                "VALUES (?, ?, ?, NULL, 'REJECTED', ?)",
                (raw, sender, message_fingerprint(str(raw)), now),
            )
        return rejected_id

    # ------------------------------------------------------------------
    # Create or update an incident from a parsed SMS
    # ------------------------------------------------------------------
    def _generate_incident_id(self, conn, now: str) -> str:
        prefix = "INC-" + now[:10].replace("-", "") + "-"
        row = conn.execute(
            "SELECT incident_id FROM incidents WHERE incident_id LIKE ? "
            "ORDER BY incident_id DESC LIMIT 1",
            (prefix + "%",),
        ).fetchone()
        next_num = 1
        if row is not None:
            try:
                next_num = int(row["incident_id"].rsplit("-", 1)[1]) + 1
            except (ValueError, IndexError):
                next_num = 1
        return f"{prefix}{next_num:04d}"

    def create_or_update(self, parsed, priority_result, location, sender=None, now=None) -> dict:
        """Create a new incident or merge into an existing open one.

        Duplicate detection:
          * exact same SMS fingerprint inside the time window -> DUPLICATE
          * same registration + same SMS timestamp, different text -> ALTERED_REPEAT
          * same registration + new timestamp inside window -> extra victim
          * different open incident within DUPLICATE_DISTANCE_KM inside window -> extra victim
        """
        now = now or utc_now()
        now_dt = dbmod.parse_iso(now)
        raw = parsed["raw"]
        fp = message_fingerprint(raw)
        window = config.DUPLICATE_TIME_WINDOW_SEC

        with dbmod.write_conn(self.db_path) as conn:
            open_incidents = conn.execute(
                "SELECT * FROM incidents WHERE state != ? ORDER BY created_at",
                (ACTIVE_EXCLUDED_STATE,),
            ).fetchall()

            # 1. Exact duplicate of a recent SMS on an open incident.
            for inc in open_incidents:
                prior = conn.execute(
                    "SELECT id, received_at FROM incoming_sms "
                    "WHERE fingerprint = ? AND incident_id = ? ORDER BY id DESC LIMIT 1",
                    (fp, inc["incident_id"]),
                ).fetchone()
                if prior is not None and _within_window(prior["received_at"], now_dt, window):
                    conn.execute(
                        "UPDATE incidents SET incoming_count = incoming_count + 1, updated_at = ? "
                        "WHERE incident_id = ?",
                        (now, inc["incident_id"]),
                    )
                    conn.execute(
                        "INSERT INTO incoming_sms (raw_message, sender, fingerprint, incident_id, result, received_at) "
                        "VALUES (?, ?, ?, ?, 'DUPLICATE', ?)",
                        (raw, sender, fp, inc["incident_id"], now),
                    )
                    log_event(
                        conn, inc["incident_id"], "DUPLICATE_SMS",
                        f"Exact duplicate SMS merged into existing incident {inc['incident_id']}; "
                        "no new incident created",
                        direction="IN", status="DUPLICATE", timestamp=now,
                    )
                    return {
                        "action": "DUPLICATE",
                        "incident_id": inc["incident_id"],
                        "is_new": False,
                        "message": "Duplicate SMS merged into existing incident",
                    }

            # 2. Failed alerts on same registration / altered repeats / multi-victim.
            for inc in open_incidents:
                same_regd = inc["regd"] == parsed["regd"]
                near_in_time = _within_window(inc["created_at"], now_dt, window)
                near_in_space = False
                if not same_regd:
                    inc_loc_ok, _ = location_engine.validate_coordinates(inc["lat"], inc["lon"])
                    if inc_loc_ok:
                        dist = location_engine.haversine_km(
                            inc["lat"], inc["lon"], parsed["lat"], parsed["lon"]
                        )
                        near_in_space = dist <= config.DUPLICATE_DISTANCE_KM

                if same_regd and near_in_time and inc["sms_timestamp"] == parsed["sms_timestamp"]:
                    conn.execute(
                        "UPDATE incidents SET incoming_count = incoming_count + 1, updated_at = ? "
                        "WHERE incident_id = ?",
                        (now, inc["incident_id"]),
                    )
                    conn.execute(
                        "INSERT INTO incoming_sms (raw_message, sender, fingerprint, incident_id, result, received_at) "
                        "VALUES (?, ?, ?, ?, 'ALTERED_REPEAT', ?)",
                        (raw, sender, fp, inc["incident_id"], now),
                    )
                    log_event(
                        conn, inc["incident_id"], "ALTERED_REPEAT",
                        "Repeat message for same registration and timestamp has different content; "
                        "kept original incident data and flagged for verification",
                        direction="IN", status="WARNING", timestamp=now,
                    )
                    return {
                        "action": "ALTERED_REPEAT",
                        "incident_id": inc["incident_id"],
                        "is_new": False,
                        "message": "Altered repeat message linked to existing incident",
                    }

                if (same_regd and near_in_time) or (near_in_space and near_in_time):
                    notes = (
                        f"Additional victim signal for {parsed['regd']}"
                        f" ({parsed['crash_type']}, impact {parsed['impact']:g}g)"
                    )
                    cur = conn.execute(
                        "INSERT INTO victims (incident_id, status, severity, notes) VALUES (?, ?, ?, ?)",
                        (inc["incident_id"], "ALERTED", parsed["severity"], notes),
                    )
                    victim_id = cur.lastrowid
                    conn.execute(
                        "UPDATE incidents SET incoming_count = incoming_count + 1, updated_at = ? "
                        "WHERE incident_id = ?",
                        (now, inc["incident_id"]),
                    )
                    conn.execute(
                        "INSERT INTO incoming_sms (raw_message, sender, fingerprint, incident_id, result, received_at) "
                        "VALUES (?, ?, ?, ?, 'MULTI_VICTIM', ?)",
                        (raw, sender, fp, inc["incident_id"], now),
                    )
                    log_event(
                        conn, inc["incident_id"], "MULTI_VICTIM",
                        f"Additional victim added under incident {inc['incident_id']}: {notes}",
                        direction="IN", status="INFO", timestamp=now,
                    )
                    return {
                        "action": "MULTI_VICTIM_ADDED",
                        "incident_id": inc["incident_id"],
                        "is_new": False,
                        "victim_id": victim_id,
                        "message": "Additional victim linked to existing incident",
                    }

            # 3. New incident.
            incident_id = self._generate_incident_id(conn, now)
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, regd, lat, lon, location_confidence, severity,
                    crash_type, impact, sensor_confidence, priority, state,
                    assigned_ambulance_id, primary_hospital_id, backup_hospital_id,
                    backup_ambulance_id, escalation_level, incoming_count,
                    sms_timestamp, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ALERT_RECEIVED', NULL, NULL,
                          NULL, NULL, 0, 1, ?, ?, ?)
                """,
                (
                    incident_id, parsed["regd"], location["lat"], location["lon"],
                    location["status"], parsed["severity"], parsed["crash_type"],
                    parsed["impact"], parsed["sensor_confidence"],
                    priority_result["priority"], parsed["sms_timestamp"], now, now,
                ),
            )
            conn.execute(
                "INSERT INTO victims (incident_id, status, severity, notes) VALUES (?, ?, ?, ?)",
                (
                    incident_id, "ALERTED", parsed["severity"],
                    f"{parsed['crash_type']}, impact {parsed['impact']:g}g, reported by {parsed['regd']}",
                ),
            )
            conn.execute(
                "INSERT INTO incoming_sms (raw_message, sender, fingerprint, incident_id, result, received_at) "
                "VALUES (?, ?, ?, ?, 'NEW', ?)",
                (raw, sender, fp, incident_id, now),
            )
            log_event(
                conn, incident_id, "ALERT_RECEIVED",
                f"SMS alert received for {parsed['regd']} at ({location['lat']:.5f}, {location['lon']:.5f}); "
                f"location {location['status']}; priority {priority_result['priority']} "
                f"(score {priority_result['score']}); reasons: {'; '.join(priority_result['reasons'])}",
                direction="IN", status="OK", timestamp=now,
            )
            return {
                "action": "NEW",
                "incident_id": incident_id,
                "is_new": True,
                "message": "New incident created",
            }

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------
    def get_incident(self, incident_id):
        with dbmod.read_conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------
    # Dispatch assignment update
    # ------------------------------------------------------------------
    def apply_dispatch(self, incident_id, ambulance_result, hospital_result, now=None) -> dict:
        """Store selected ambulance and hospitals, and mark the ambulance BUSY."""
        now = now or utc_now()
        amb = ambulance_result.get("selected") if ambulance_result else None
        hosp = hospital_result or {}
        primary_h = hosp.get("primary")
        backup_h = hosp.get("backup")
        backup_amb = None
        if ambulance_result and ambulance_result.get("alternatives"):
            backup_amb = ambulance_result["alternatives"][0]

        with dbmod.write_conn(self.db_path) as conn:
            conn.execute(
                "UPDATE incidents SET assigned_ambulance_id = ?, primary_hospital_id = ?, "
                "backup_hospital_id = ?, backup_ambulance_id = ?, "
                "ambulance_straight_km = ?, ambulance_eta_min = ?, "
                "hospital_straight_km = ?, hospital_eta_min = ?, updated_at = ? "
                "WHERE incident_id = ?",
                (
                    amb["id"] if amb else None,
                    primary_h["id"] if primary_h else None,
                    backup_h["id"] if backup_h else None,
                    backup_amb["id"] if backup_amb else None,
                    amb["straight_km"] if amb else None,
                    amb["eta_min"] if amb else None,
                    primary_h["straight_km"] if primary_h else None,
                    primary_h["eta_min"] if primary_h else None,
                    now, incident_id,
                ),
            )
            if amb:
                conn.execute(
                    "UPDATE ambulance_status SET status = 'BUSY', active_incident_id = ?, last_updated = ? "
                    "WHERE ems_id = ?",
                    (incident_id, now, amb["id"]),
                )
        return {
            "assigned_ambulance_id": amb["id"] if amb else None,
            "primary_hospital_id": primary_h["id"] if primary_h else None,
            "backup_hospital_id": backup_h["id"] if backup_h else None,
            "backup_ambulance_id": backup_amb["id"] if backup_amb else None,
        }

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------
    @staticmethod
    def next_state(current_state):
        try:
            idx = config.INCIDENT_STATES.index(current_state)
        except ValueError:
            return None
        if idx + 1 < len(config.INCIDENT_STATES):
            return config.INCIDENT_STATES[idx + 1]
        return None

    def transition_incident(self, incident_id, new_state=None, actor="SYSTEM", message=None) -> dict:
        """Advance the incident state machine by exactly one step.

        Strict order: ALERT_RECEIVED -> EMS_NOTIFIED -> EMS_ACKNOWLEDGED ->
        ENROUTE -> ARRIVED -> INCIDENT_CLOSED. No skipping. An ACK alone sets
        only EMS_ACKNOWLEDGED.
        """
        now = utc_now()
        with dbmod.write_conn(self.db_path) as conn:
            inc = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if inc is None:
                return {"ok": False, "error": f"incident {incident_id} not found"}
            current = inc["state"]
            expected = self.next_state(current)
            if new_state is None:
                new_state = expected
            if expected is None:
                return {"ok": False, "error": f"incident {incident_id} is already closed"}
            if new_state == current:
                return {"ok": True, "unchanged": True, "state": current}
            if new_state != expected:
                return {
                    "ok": False,
                    "error": f"invalid transition {current} -> {new_state}; next valid state is {expected}",
                }

            conn.execute(
                "UPDATE incidents SET state = ?, updated_at = ? WHERE incident_id = ?",
                (new_state, now, incident_id),
            )
            msg = message or f"State changed {current} -> {new_state} by {actor}"
            log_event(conn, incident_id, new_state, msg, direction="SYSTEM",
                      status="OK", timestamp=now)
            victim_status = VICTIM_STATUS_BY_STATE.get(new_state)
            if victim_status:
                conn.execute(
                    "UPDATE victims SET status = ? WHERE incident_id = ?",
                    (victim_status, incident_id),
                )

            if new_state == "ENROUTE" and inc["assigned_ambulance_id"]:
                conn.execute(
                    "UPDATE ambulance_status SET status = 'ENROUTE', last_updated = ? "
                    "WHERE ems_id = ? AND active_incident_id = ?",
                    (now, inc["assigned_ambulance_id"], incident_id),
                )
            elif new_state == "ARRIVED" and inc["assigned_ambulance_id"]:
                conn.execute(
                    "UPDATE ambulance_status SET status = 'ARRIVED', last_updated = ? "
                    "WHERE ems_id = ? AND active_incident_id = ?",
                    (now, inc["assigned_ambulance_id"], incident_id),
                )
            elif new_state == "INCIDENT_CLOSED":
                if inc["assigned_ambulance_id"]:
                    conn.execute(
                        "UPDATE ambulance_status SET status = 'AVAILABLE', active_incident_id = NULL, "
                        "last_updated = ? WHERE ems_id = ? AND active_incident_id = ?",
                        (now, inc["assigned_ambulance_id"], incident_id),
                    )
            return {"ok": True, "state": new_state, "previous_state": current}

    def mark_ack(self, incident_id, phone=None, actor="EMS") -> dict:
        """Record an ACK. Moves EMS_NOTIFIED -> EMS_ACKNOWLEDGED only."""
        now = utc_now()
        with dbmod.write_conn(self.db_path) as conn:
            inc = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if inc is None:
                return {"ok": False, "error": f"incident {incident_id} not found"}
            state = inc["state"]
            if state == "EMS_ACKNOWLEDGED" or config.INCIDENT_STATES.index(state) > config.INCIDENT_STATES.index("EMS_ACKNOWLEDGED"):
                return {"ok": True, "unchanged": True, "state": state, "already_acked": True}
            if state != "EMS_NOTIFIED":
                return {
                    "ok": False,
                    "error": f"cannot ACK in state {state}; EMS must be notified first",
                }

            # Find the notification to mark as acknowledged.
            notif = None
            if phone:
                notif = conn.execute(
                    "SELECT * FROM notifications WHERE incident_id = ? AND acked_at IS NULL "
                    "AND (recipient_phone = ? OR actual_phone = ?) ORDER BY id DESC LIMIT 1",
                    (incident_id, phone, phone),
                ).fetchone()
            if notif is None:
                notif = conn.execute(
                    "SELECT * FROM notifications WHERE incident_id = ? AND acked_at IS NULL "
                    "AND recipient_role IN ('PRIMARY_EMS', 'CONTACT_1') ORDER BY id DESC LIMIT 1",
                    (incident_id,),
                ).fetchone()
            if notif is None:
                notif = conn.execute(
                    "SELECT * FROM notifications WHERE incident_id = ? AND acked_at IS NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (incident_id,),
                ).fetchone()

            ack_seconds = None
            if notif is not None:
                sent_dt = dbmod.parse_iso(notif["sent_at"])
                now_dt = dbmod.parse_iso(now)
                if sent_dt and now_dt:
                    ack_seconds = round(max(0.0, (now_dt - sent_dt).total_seconds()), 3)
                conn.execute(
                    "UPDATE notifications SET status = 'ACKED', acked_at = ?, ack_seconds = ? WHERE id = ?",
                    (now, ack_seconds, notif["id"]),
                )
                import analytics
                analytics.record_ack(conn, notif["recipient_phone"], ack_seconds or 0.0)

            conn.execute(
                "UPDATE incidents SET state = 'EMS_ACKNOWLEDGED', updated_at = ? WHERE incident_id = ?",
                (now, incident_id),
            )
            log_event(
                conn, incident_id, "EMS_ACKNOWLEDGED",
                f"ACK received from {phone or (notif['recipient_phone'] if notif else actor)}"
                f" after {ack_seconds if ack_seconds is not None else 'n/a'} s; "
                "state is EMS_ACKNOWLEDGED (not advanced to ENROUTE)",
                direction="IN", status="OK", timestamp=now,
            )
            conn.execute(
                "UPDATE victims SET status = ? WHERE incident_id = ?",
                (VICTIM_STATUS_BY_STATE["EMS_ACKNOWLEDGED"], incident_id),
            )
            return {
                "ok": True,
                "state": "EMS_ACKNOWLEDGED",
                "previous_state": state,
                "ack_seconds": ack_seconds,
                "notification_id": notif["id"] if notif else None,
            }

    # ------------------------------------------------------------------
    # Victims and ambulance status
    # ------------------------------------------------------------------
    def add_victim(self, incident_id, status="ALERTED", severity="UNKNOWN", notes=None) -> dict:
        now = utc_now()
        with dbmod.write_conn(self.db_path) as conn:
            inc = conn.execute(
                "SELECT incident_id FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if inc is None:
                return {"ok": False, "error": f"incident {incident_id} not found"}
            cur = conn.execute(
                "INSERT INTO victims (incident_id, status, severity, notes) VALUES (?, ?, ?, ?)",
                (incident_id, status, severity, notes),
            )
            conn.execute(
                "UPDATE incidents SET updated_at = ? WHERE incident_id = ?", (now, incident_id)
            )
            log_event(
                conn, incident_id, "VICTIM_ADDED",
                f"Victim #{cur.lastrowid} added: status={status}, severity={severity}, notes={notes or '-'}",
                direction="SYSTEM", status="OK", timestamp=now,
            )
            return {"ok": True, "victim_id": cur.lastrowid, "incident_id": incident_id}

    def set_ambulance_status(self, ems_id, status, incident_id=None) -> dict:
        now = utc_now()
        if status not in config.AMBULANCE_STATUSES:
            return {"ok": False, "error": f"invalid status {status}; allowed: {config.AMBULANCE_STATUSES}"}
        with dbmod.write_conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, name FROM ems WHERE id = ? AND kind = 'ambulance'", (ems_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": f"ambulance {ems_id} not found"}
            prev = conn.execute(
                "SELECT * FROM ambulance_status WHERE ems_id = ?", (ems_id,)
            ).fetchone()
            active = None
            if status == "BUSY":
                active = incident_id or (prev["active_incident_id"] if prev else None)
            elif status in ("ENROUTE", "ARRIVED"):
                active = incident_id or (prev["active_incident_id"] if prev else None)
            conn.execute(
                "INSERT INTO ambulance_status (ems_id, status, active_incident_id, last_updated) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(ems_id) DO UPDATE SET "
                "status = excluded.status, active_incident_id = excluded.active_incident_id, "
                "last_updated = excluded.last_updated",
                (ems_id, status, active, now),
            )
            log_event(
                conn, active, "AMBULANCE_STATUS",
                f"{row['name']} status changed to {status}",
                direction="SYSTEM", status="OK", timestamp=now,
            )
            return {"ok": True, "ems_id": ems_id, "status": status, "name": row["name"]}
