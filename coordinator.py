"""End-to-end coordinator: SMS in -> priority -> dispatch -> escalation/analytics."""

import threading
import time
from pathlib import Path

import analytics
import ambulance_engine
import config
import db as dbmod
import db_init
import hospital_engine
import location_engine
import priority_engine
from escalation_engine import EscalationEngine
from incident_manager import IncidentManager
from sms_gateway import SMSGateway
from sms_parser import parse_sms


class TheeramSystem:
    """Owns the pipeline and exposes the operations used by server, sim and tests."""

    def __init__(self, db_path=None, gateway=None, escalation_timeout=None,
                 followup_timeout=None, poll_interval=None, start_scheduler=True):
        self.db_path = str(Path(db_path)) if db_path else str(config.DB_PATH)
        if not Path(self.db_path).exists():
            db_init.init_db(self.db_path)
        self.gateway = gateway if gateway is not None else SMSGateway()
        self.incident_manager = IncidentManager(self.db_path)
        self.escalation = EscalationEngine(
            self.db_path, self.gateway,
            escalation_timeout=escalation_timeout,
            followup_timeout=followup_timeout,
            poll_interval=poll_interval,
        )
        self._loc_lock = threading.Lock()
        self.last_valid_location = None
        if start_scheduler:
            self.escalation.start()

    # ------------------------------------------------------------------
    # Incoming SMS pipeline
    # ------------------------------------------------------------------
    def process_sms(self, raw_message, sender="SIM_INJECT") -> dict:
        t0 = time.perf_counter()
        parsed_res = parse_sms(raw_message)
        if not parsed_res["ok"]:
            raw_text = "" if raw_message is None else str(raw_message)
            self.incident_manager.record_rejected(raw_text, parsed_res["reason"], sender)
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": parsed_res["reason"],
                "raw": raw_text,
            }

        parsed = parsed_res["data"]
        priority = priority_engine.classify_priority(
            parsed["severity"], parsed["impact"], parsed["status"],
            parsed["sensor_confidence"],
        )
        priority_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        with self._loc_lock:
            last_valid = self.last_valid_location
        location = location_engine.assess_location(
            parsed["lat"], parsed["lon"], parsed["sensor_confidence"], last_valid
        )
        if location["status"] in ("HIGH", "MEDIUM"):
            with self._loc_lock:
                self.last_valid_location = (parsed["lat"], parsed["lon"])

        inc_res = self.incident_manager.create_or_update(
            parsed, priority, location, sender=sender
        )
        incident_id = inc_res["incident_id"]

        if not inc_res["is_new"]:
            return {
                "accepted": True,
                "status": inc_res["action"],
                "incident_id": incident_id,
                "duplicate": True,
                "message": inc_res["message"],
                "priority": priority["priority"],
                "priority_score": priority["score"],
                "priority_reasons": priority["reasons"],
                "priority_elapsed_ms": priority_elapsed_ms,
                "location": location,
                "reported": {
                    "regd": parsed["regd"], "severity": parsed["severity"],
                    "crash_type": parsed["crash_type"], "impact": parsed["impact"],
                    "sensor_confidence": parsed["sensor_confidence"],
                    "sms_timestamp": parsed["sms_timestamp"],
                },
            }

        # New incident: select available ambulance and suitable hospital.
        with dbmod.read_conn(self.db_path) as conn:
            amb_result = ambulance_engine.select_ambulance(
                conn, location["lat"], location["lon"], priority=priority["priority"]
            )
            hosp_result = hospital_engine.select_hospital(
                conn, location["lat"], location["lon"], priority=priority["priority"]
            )

        self.incident_manager.apply_dispatch(incident_id, amb_result, hosp_result)

        base = {
            "incident_id": incident_id,
            "priority": priority["priority"],
            "regd": parsed["regd"],
            "crash_type": parsed["crash_type"],
            "lat": location["lat"],
            "lon": location["lon"],
        }
        notification = None
        amb = amb_result["selected"]
        if amb is not None:
            payload = self.escalation.build_payload(**base, recipient_role="PRIMARY_EMS")
            notification = self.escalation.notify(
                incident_id, "PRIMARY_EMS", amb["phone"], payload, escalation_level=0
            )
        elif hosp_result["primary"] is not None:
            # No ambulance found anywhere: alert the hospital directly.
            payload = self.escalation.build_payload(**base, recipient_role="HOSPITAL")
            notification = self.escalation.notify(
                incident_id, "HOSPITAL", hosp_result["primary"]["phone"], payload,
                escalation_level=0,
            )

        trans = self.incident_manager.transition_incident(
            incident_id, "EMS_NOTIFIED", actor="SYSTEM",
            message=(
                f"Dispatched: ambulance={amb['name'] if amb else 'NONE'}; "
                f"primary hospital={hosp_result['primary']['name'] if hosp_result['primary'] else 'NONE'}; "
                f"backup hospital={hosp_result['backup']['name'] if hosp_result['backup'] else 'NONE'}; "
                f"radius used={amb_result['radius_used_km']:g} km"
                f"{' (expanded)' if amb_result['radius_expanded'] else ''}"
            ),
        )

        return {
            "accepted": True,
            "status": "NEW_INCIDENT",
            "incident_id": incident_id,
            "duplicate": False,
            "message": "Incident created and EMS notified",
            "priority": priority["priority"],
            "priority_score": priority["score"],
            "priority_reasons": priority["reasons"],
            "priority_elapsed_ms": priority_elapsed_ms,
            "location": location,
            "ambulance": {
                "selected": amb,
                "alternatives": amb_result["alternatives"],
                "radius_used_km": amb_result["radius_used_km"],
                "radius_expanded": amb_result["radius_expanded"],
                "reason": amb_result["reason"],
            },
            "hospital": {
                "primary": hosp_result["primary"],
                "backup": hosp_result["backup"],
                "required_trauma_level": hosp_result["required_trauma_level"],
            },
            "notification": notification,
            "state": trans.get("state", "EMS_NOTIFIED"),
            "reported": {
                "regd": parsed["regd"], "severity": parsed["severity"],
                "crash_type": parsed["crash_type"], "impact": parsed["impact"],
                "sensor_confidence": parsed["sensor_confidence"],
                "sms_timestamp": parsed["sms_timestamp"],
            },
        }

    # ------------------------------------------------------------------
    # Incident actions
    # ------------------------------------------------------------------
    def ack_incident(self, incident_id, phone=None):
        return self.incident_manager.mark_ack(incident_id, phone=phone)

    def advance_incident(self, incident_id, target_state=None, actor="EMS"):
        return self.incident_manager.transition_incident(
            incident_id, target_state, actor=actor
        )

    def escalate_now(self, incident_id, reason="manual escalation"):
        return self.escalation.escalate_incident(incident_id, reason=reason)

    def escalate_incident(self, incident_id, reason="manual escalation"):
        """Alias used by tests and scripts."""
        return self.escalation.escalate_incident(incident_id, reason=reason)

    def followup_now(self, incident_id):
        return self.escalation.followup_escalation(incident_id)

    def add_victim(self, incident_id, status="ALERTED", severity="UNKNOWN", notes=None):
        return self.incident_manager.add_victim(incident_id, status, severity, notes)

    def set_ambulance_status(self, ems_id, status, incident_id=None):
        return self.incident_manager.set_ambulance_status(ems_id, status, incident_id)

    def set_link_online(self, online: bool):
        self.gateway.set_online(bool(online))
        return {"online": bool(online)}

    def retry_pending(self):
        return self.escalation.retry_pending()

    # ------------------------------------------------------------------
    # Read models for API and dashboard
    # ------------------------------------------------------------------
    def _ems_info(self, conn, ems_id, lat=None, lon=None):
        if not ems_id:
            return None
        row = conn.execute(
            """
            SELECT e.id, e.name, e.kind, e.lat, e.lon, e.phone, e.trauma_level,
                   s.status AS ambulance_status, s.active_incident_id,
                   s.last_updated AS ambulance_status_updated,
                   h.status AS hospital_status, h.verified AS hospital_verified
            FROM ems e
            LEFT JOIN ambulance_status s ON s.ems_id = e.id
            LEFT JOIN hospital_status h ON h.ems_id = e.id
            WHERE e.id = ?
            """,
            (ems_id,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if lat is not None and lon is not None:
            straight = location_engine.haversine_km(lat, lon, d["lat"], d["lon"])
            d["straight_km"] = round(straight, 3)
            d["road_km"] = location_engine.estimate_road_distance_km(straight)
            d["eta_min"] = location_engine.estimate_eta_minutes(straight)
        return d

    def get_incident_detail(self, incident_id):
        with dbmod.read_conn(self.db_path) as conn:
            inc_row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if inc_row is None:
                return None
            inc = dict(inc_row)
            lat, lon = inc["lat"], inc["lon"]
            victims = [dict(r) for r in conn.execute(
                "SELECT id, incident_id, status, severity, notes FROM victims "
                "WHERE incident_id = ? ORDER BY id", (incident_id,)
            ).fetchall()]
            events = [dict(r) for r in conn.execute(
                "SELECT id, incident_id, event_type, message, direction, status, timestamp "
                "FROM event_logs WHERE incident_id = ? ORDER BY id", (incident_id,)
            ).fetchall()]
            notifications = [dict(r) for r in conn.execute(
                "SELECT id, incident_id, recipient_role, recipient_phone, actual_phone, "
                "payload, status, escalation_level, sent_at, acked_at, ack_seconds "
                "FROM notifications WHERE incident_id = ? ORDER BY id", (incident_id,)
            ).fetchall()]
            pending = [dict(r) for r in conn.execute(
                "SELECT id, incident_id, recipient_phone, actual_phone, payload, retries, "
                "status, last_attempt_at, created_at FROM pending_queue "
                "WHERE incident_id = ? ORDER BY id", (incident_id,)
            ).fetchall()]
            detail = {
                "incident": inc,
                "ambulance": self._ems_info(conn, inc["assigned_ambulance_id"], lat, lon),
                "backup_ambulance": self._ems_info(conn, inc["backup_ambulance_id"], lat, lon),
                "primary_hospital": self._ems_info(conn, inc["primary_hospital_id"], lat, lon),
                "backup_hospital": self._ems_info(conn, inc["backup_hospital_id"], lat, lon),
                "victims": victims,
                "events": events,
                "notifications": notifications,
                "pending": pending,
            }
            return detail

    def list_incidents(self, active_only=False, limit=50):
        with dbmod.read_conn(self.db_path) as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT incident_id FROM incidents WHERE state != 'INCIDENT_CLOSED' "
                    "ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT incident_id FROM incidents ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        result = []
        for r in rows:
            detail = self.get_incident_detail(r["incident_id"])
            if detail:
                result.append(detail)
        return result

    def list_ems(self):
        with dbmod.read_conn(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT e.id, e.name, e.kind, e.lat, e.lon, e.phone, e.trauma_level,
                       s.status AS ambulance_status, s.active_incident_id,
                       s.last_updated AS ambulance_status_updated,
                       h.status AS hospital_status, h.verified AS hospital_verified
                FROM ems e
                LEFT JOIN ambulance_status s ON s.ems_id = e.id
                LEFT JOIN hospital_status h ON h.ems_id = e.id
                ORDER BY e.kind, e.id
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def list_rejected(self, limit=100):
        with dbmod.read_conn(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, raw_message, reason, received_at FROM rejected_messages "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def list_pending(self, limit=100):
        with dbmod.read_conn(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, incident_id, recipient_phone, actual_phone, payload, retries, "
                "status, last_attempt_at, created_at FROM pending_queue "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def list_events(self, incident_id=None, limit=200):
        with dbmod.read_conn(self.db_path) as conn:
            if incident_id:
                rows = conn.execute(
                    "SELECT id, incident_id, event_type, message, direction, status, timestamp "
                    "FROM event_logs WHERE incident_id = ? ORDER BY id DESC LIMIT ?",
                    (incident_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, incident_id, event_type, message, direction, status, timestamp "
                    "FROM event_logs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def coverage_report(self):
        with dbmod.read_conn(self.db_path) as conn:
            return analytics.coverage_gap_report(conn)

    def response_metrics(self):
        with dbmod.read_conn(self.db_path) as conn:
            return analytics.response_time_metrics(conn)

    def contacts_report(self):
        with dbmod.read_conn(self.db_path) as conn:
            return analytics.contact_reliability_report(conn)

    def status(self) -> dict:
        gw = self.gateway.status()
        return {
            "service": "THEERAM local emergency coordination",
            "database": self.db_path,
            "test_mode": config.TEST_MODE,
            "test_phone_number": config.TEST_PHONE_NUMBER if config.TEST_MODE else None,
            "escalation_timeout_sec": self.escalation.escalation_timeout,
            "followup_timeout_sec": self.escalation.followup_timeout,
            "sms_retry_count": config.SMS_RETRY_COUNT,
            "initial_radius_km": config.INITIAL_RADIUS_KM,
            "max_radius_km": config.MAX_RADIUS_KM,
            "radius_step_km": config.RADIUS_STEP_KM,
            "gateway": gw,
            "states": config.INCIDENT_STATES,
            "ambulance_statuses": config.AMBULANCE_STATUSES,
            "priority_levels": config.PRIORITY_LEVELS,
        }

    # ------------------------------------------------------------------
    # Demo reset
    # ------------------------------------------------------------------
    def reset(self):
        """Stop timers, recreate and reseed the database, then restart timers."""
        was_running = self.escalation._thread is not None and self.escalation._thread.is_alive()
        self.escalation.stop()
        with self._loc_lock:
            self.last_valid_location = None
        db_init.init_db(self.db_path, reset=True)
        if was_running:
            self.escalation.start()
        return {"ok": True, "message": "Database reset and reseeded"}
