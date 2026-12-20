"""Notification delivery, ACK timers, timeout escalation and dead-zone retry queue."""

import threading

import config
import db as dbmod
import analytics
import ambulance_engine
from db import log_event, utc_now


class EscalationEngine:
    def __init__(self, db_path=None, gateway=None, escalation_timeout=None,
                 followup_timeout=None, poll_interval=None):
        self.db_path = db_path
        self.gateway = gateway
        self.escalation_timeout = (
            config.ESCALATION_TIMEOUT_SEC if escalation_timeout is None
            else float(escalation_timeout)
        )
        self.followup_timeout = (
            config.FOLLOWUP_TIMEOUT_SEC if followup_timeout is None
            else float(followup_timeout)
        )
        self.poll_interval = min(
            config.ESCALATION_POLL_SEC if poll_interval is None else float(poll_interval),
            max(0.02, self.escalation_timeout / 4.0),
        )
        self._stop_event = threading.Event()
        self._thread = None
        self._tick_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Scheduler thread
    # ------------------------------------------------------------------
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="theeram-escalation-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run_loop(self):
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.process_due()
                if self.gateway is not None and self.gateway.online:
                    self.retry_pending()
            except Exception as exc:
                # Never let the scheduler die; record the problem.
                print(f"[escalation] scheduler error: {exc}")

    # ------------------------------------------------------------------
    # Payloads
    # ------------------------------------------------------------------
    @staticmethod
    def build_payload(incident_id, priority, regd, crash_type, lat, lon,
                      recipient_role, test_mode=None) -> str:
        tm = config.TEST_MODE if test_mode is None else test_mode
        prefix = "[TEST]" if tm else "[THEERAM]"
        return (
            f"{prefix} EMERGENCY {incident_id} | PRIORITY {priority} | {crash_type} | "
            f"VEHICLE {regd} | LOC {lat:.5f},{lon:.5f} | ROLE {recipient_role} | "
            "Reply ACK with incident ID"
        )

    # ------------------------------------------------------------------
    # Send one notification (with dedupe and pending-queue integration)
    # ------------------------------------------------------------------
    def notify(self, incident_id, recipient_role, recipient_phone, payload,
               escalation_level=0) -> dict:
        """Send a notification once. Failures stay PENDING in pending_queue."""
        now = utc_now()
        actual_phone = (
            config.TEST_PHONE_NUMBER if self.gateway.test_mode else recipient_phone
        )
        with self._tick_lock:
            with dbmod.write_conn(self.db_path) as conn:
                exists = conn.execute(
                    "SELECT id FROM notifications WHERE incident_id = ? AND recipient_role = ? "
                    "AND recipient_phone = ? AND escalation_level = ?",
                    (incident_id, recipient_role, recipient_phone, escalation_level),
                ).fetchone()
                if exists is not None:
                    return {
                        "ok": True, "skipped": True,
                        "reason": f"{recipient_role} already notified at escalation level {escalation_level}",
                        "notification_id": exists["id"],
                    }

                cur = conn.execute(
                    "INSERT INTO notifications (incident_id, recipient_role, recipient_phone, "
                    "actual_phone, payload, status, escalation_level, sent_at) "
                    "VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                    (incident_id, recipient_role, recipient_phone, actual_phone,
                     payload, escalation_level, now),
                )
                notification_id = cur.lastrowid

                cur = conn.execute(
                    "INSERT INTO pending_queue (incident_id, recipient_phone, actual_phone, "
                    "payload, retries, status, last_attempt_at, notification_id, created_at) "
                    "VALUES (?, ?, ?, ?, 0, 'PENDING', ?, ?, ?)",
                    (incident_id, recipient_phone, actual_phone, payload,
                     now, notification_id, now),
                )
                pending_id = cur.lastrowid

                analytics.record_notification_sent(conn, recipient_phone)

                result = self.gateway.send_sms(recipient_phone, payload)
                ok = result["ok"]
                error = result.get("error")

                if ok:
                    conn.execute(
                        "UPDATE pending_queue SET status = 'SENT', actual_phone = ? WHERE id = ?",
                        (result["actual_phone"], pending_id),
                    )
                    conn.execute(
                        "UPDATE notifications SET status = 'SENT', actual_phone = ? WHERE id = ?",
                        (result["actual_phone"], notification_id),
                    )
                    log_event(
                        conn, incident_id, "NOTIFICATION_SENT",
                        f"{recipient_role} -> {recipient_phone} via {result['actual_phone']} "
                        f"[{result['mode']}]: {payload}",
                        direction="OUT", status="SENT", timestamp=utc_now(),
                    )
                    status = "SENT"
                else:
                    conn.execute(
                        "UPDATE pending_queue SET last_attempt_at = ?, actual_phone = ? WHERE id = ?",
                        (utc_now(), result["actual_phone"], pending_id),
                    )
                    log_event(
                        conn, incident_id, "NOTIFICATION_FAILED",
                        f"{recipient_role} -> {recipient_phone} not delivered: {error}; "
                        f"queued as pending (id {pending_id})",
                        direction="OUT", status="PENDING", timestamp=utc_now(),
                    )
                    status = "PENDING"

                return {
                    "ok": ok,
                    "skipped": False,
                    "notification_id": notification_id,
                    "pending_id": pending_id,
                    "status": status,
                    "actual_phone": result["actual_phone"],
                    "error": error,
                }

    # ------------------------------------------------------------------
    # Dead-zone retry queue
    # ------------------------------------------------------------------
    def retry_pending(self) -> dict:
        """Retry PENDING queue rows up to SMS_RETRY_COUNT. No duplicate incidents."""
        result_summary = {"attempted": 0, "sent": 0, "failed": 0, "dead": 0}
        with self._tick_lock:
            with dbmod.read_conn(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM pending_queue WHERE status = 'PENDING' AND retries < ? "
                    "ORDER BY id",
                    (config.SMS_RETRY_COUNT,),
                ).fetchall()
            for row in rows:
                result_summary["attempted"] += 1
                result = self.gateway.send_sms(row["recipient_phone"], row["payload"])
                now = utc_now()
                with dbmod.write_conn(self.db_path) as conn:
                    # Re-check the row in case another path updated it.
                    fresh = conn.execute(
                        "SELECT * FROM pending_queue WHERE id = ?", (row["id"],)
                    ).fetchone()
                    if fresh is None or fresh["status"] != "PENDING":
                        continue
                    retries = int(fresh["retries"]) + 1
                    if result["ok"]:
                        conn.execute(
                            "UPDATE pending_queue SET status = 'SENT', retries = ?, "
                            "actual_phone = ?, last_attempt_at = ? WHERE id = ?",
                            (retries, result["actual_phone"], now, fresh["id"]),
                        )
                        if fresh["notification_id"]:
                            conn.execute(
                                "UPDATE notifications SET status = 'SENT', actual_phone = ? WHERE id = ?",
                                (result["actual_phone"], fresh["notification_id"]),
                            )
                        log_event(
                            conn, fresh["incident_id"], "NOTIFICATION_RETRY_SENT",
                            f"Queued SMS id {fresh['id']} delivered to {result['actual_phone']} "
                            f"[{result['mode']}] after {retries} attempt(s)",
                            direction="OUT", status="SENT", timestamp=now,
                        )
                        result_summary["sent"] += 1
                    elif retries >= config.SMS_RETRY_COUNT:
                        conn.execute(
                            "UPDATE pending_queue SET status = 'DEAD', retries = ?, "
                            "actual_phone = ?, last_attempt_at = ? WHERE id = ?",
                            (retries, result["actual_phone"], now, fresh["id"]),
                        )
                        if fresh["notification_id"]:
                            conn.execute(
                                "UPDATE notifications SET status = 'FAILED' WHERE id = ?",
                                (fresh["notification_id"],),
                            )
                        analytics.record_delivery_failed(conn, fresh["recipient_phone"])
                        log_event(
                            conn, fresh["incident_id"], "NOTIFICATION_DEAD",
                            f"Queued SMS id {fresh['id']} failed after {retries} attempts: "
                            f"{result.get('error')}",
                            direction="OUT", status="FAILED", timestamp=now,
                        )
                        result_summary["dead"] += 1
                    else:
                        conn.execute(
                            "UPDATE pending_queue SET retries = ?, actual_phone = ?, "
                            "last_attempt_at = ? WHERE id = ?",
                            (retries, result["actual_phone"], now, fresh["id"]),
                        )
                        log_event(
                            conn, fresh["incident_id"], "NOTIFICATION_RETRY_FAILED",
                            f"Queued SMS id {fresh['id']} retry {retries} failed: "
                            f"{result.get('error')}",
                            direction="OUT", status="PENDING", timestamp=now,
                        )
                        result_summary["failed"] += 1
        return result_summary

    # ------------------------------------------------------------------
    # Timeout scanning
    # ------------------------------------------------------------------
    def _elapsed_since(self, ts, now_dt) -> float:
        parsed = dbmod.parse_iso(ts)
        if parsed is None or now_dt is None:
            return 0.0
        return max(0.0, (now_dt - parsed).total_seconds())

    def process_due(self) -> list:
        """Check open incidents for due escalations and run them."""
        now_dt = dbmod.parse_iso(utc_now())
        due_no_ack = []
        due_followup = []
        then = utc_now()
        with dbmod.read_conn(self.db_path) as conn:
            incidents = conn.execute(
                "SELECT * FROM incidents WHERE state IN ('EMS_NOTIFIED', 'EMS_ACKNOWLEDGED') "
                "AND escalation_level = 0"
            ).fetchall()
            for inc in incidents:
                iid = inc["incident_id"]
                if inc["state"] == "EMS_NOTIFIED":
                    notif = conn.execute(
                        "SELECT sent_at FROM notifications WHERE incident_id = ? "
                        "AND recipient_role IN ('PRIMARY_EMS', 'HOSPITAL') "
                        "ORDER BY id ASC LIMIT 1",
                        (iid,),
                    ).fetchone()
                    if notif is not None and self._elapsed_since(notif["sent_at"], now_dt) >= self.escalation_timeout:
                        due_no_ack.append(iid)
                elif inc["state"] == "EMS_ACKNOWLEDGED":
                    already = conn.execute(
                        "SELECT id FROM event_logs WHERE incident_id = ? AND event_type = 'FOLLOWUP_ESCALATED' LIMIT 1",
                        (iid,),
                    ).fetchone()
                    if already is not None:
                        continue
                    notif = conn.execute(
                        "SELECT acked_at FROM notifications WHERE incident_id = ? "
                        "AND acked_at IS NOT NULL ORDER BY acked_at DESC LIMIT 1",
                        (iid,),
                    ).fetchone()
                    if notif is not None and self._elapsed_since(notif["acked_at"], now_dt) >= self.followup_timeout:
                        due_followup.append(iid)

        executed = []
        for iid in due_no_ack:
            res = self.escalate_incident(iid, reason="no ACK before timeout")
            if res.get("escalated"):
                executed.append({"incident_id": iid, "type": "NO_ACK_ESCALATION", **res})
        for iid in due_followup:
            res = self.followup_escalation(iid)
            if res.get("escalated"):
                executed.append({"incident_id": iid, "type": "FOLLOWUP_ESCALATION", **res})
        return executed

    def _incident_context(self, conn, incident_id):
        inc = conn.execute(
            "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
        ).fetchone()
        if inc is None:
            return None
        amb = None
        if inc["assigned_ambulance_id"]:
            amb = conn.execute(
                "SELECT * FROM ems WHERE id = ?", (inc["assigned_ambulance_id"],)
            ).fetchone()
        hosp = None
        if inc["primary_hospital_id"]:
            hosp = conn.execute(
                "SELECT * FROM ems WHERE id = ?", (inc["primary_hospital_id"],)
            ).fetchone()
        return inc, amb, hosp

    # ------------------------------------------------------------------
    # Timeout escalation: Contact 2 + hospital + backup ambulance
    # ------------------------------------------------------------------
    def escalate_incident(self, incident_id, reason="no ACK before timeout") -> dict:
        with self._tick_lock:
            with dbmod.write_conn(self.db_path) as conn:
                ctx = self._incident_context(conn, incident_id)
                if ctx is None:
                    return {"escalated": False, "error": f"incident {incident_id} not found"}
                inc, amb, hosp = ctx
                if inc["state"] != "EMS_NOTIFIED":
                    return {
                        "escalated": False,
                        "reason": f"incident state is {inc['state']}, not EMS_NOTIFIED",
                    }
                if inc["escalation_level"] >= 1:
                    return {"escalated": False, "reason": "already escalated; duplicate suppressed"}
                if not inc["assigned_ambulance_id"]:
                    return {"escalated": False, "reason": "no assigned ambulance to time out"}

                # Mark primary contact missed.
                primary_notif = conn.execute(
                    "SELECT * FROM notifications WHERE incident_id = ? "
                    "AND recipient_role IN ('PRIMARY_EMS', 'CONTACT_1') AND acked_at IS NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (incident_id,),
                ).fetchone()
                if primary_notif is not None:
                    conn.execute(
                        "UPDATE notifications SET status = 'MISSED' WHERE id = ?",
                        (primary_notif["id"],),
                    )
                    analytics.record_missed(conn, primary_notif["recipient_phone"])
                else:
                    analytics.record_missed(conn, amb["phone"] if amb else config.TEST_PHONE_NUMBER)

                # Choose backup ambulance (next suitable available unit).
                backup_amb = None
                amb_result = ambulance_engine.select_ambulance(
                    conn, inc["lat"], inc["lon"], priority=inc["priority"],
                    exclude_ids=[inc["assigned_ambulance_id"]],
                )
                backup_amb = amb_result.get("selected")
                if backup_amb:
                    conn.execute(
                        "UPDATE incidents SET backup_ambulance_id = ? WHERE incident_id = ?",
                        (backup_amb["id"], incident_id),
                    )
                conn.execute(
                    "UPDATE incidents SET escalation_level = 1, updated_at = ? WHERE incident_id = ?",
                    (utc_now(), incident_id),
                )
                log_event(
                    conn, incident_id, "ESCALATED",
                    f"No ACK from primary contact before {self.escalation_timeout:g}s timeout "
                    f"({reason}); escalating to Contact 2, hospital and backup ambulance",
                    direction="SYSTEM", status="ALERT", timestamp=utc_now(),
                )

            # Send the three escalation notifications outside the write lock.
            base = {
                "incident_id": incident_id, "priority": inc["priority"], "regd": inc["regd"],
                "crash_type": inc["crash_type"], "lat": inc["lat"], "lon": inc["lon"],
            }
            sent = []
            c2_payload = self.build_payload(**base, recipient_role="CONTACT_2")
            sent.append({
                "role": "CONTACT_2",
                **self.notify(incident_id, "CONTACT_2", config.CONTACT_2_PHONE,
                              c2_payload, escalation_level=1),
            })
            if hosp is not None:
                hosp_payload = self.build_payload(**base, recipient_role="HOSPITAL")
                sent.append({
                    "role": "HOSPITAL",
                    **self.notify(incident_id, "HOSPITAL", hosp["phone"],
                                  hosp_payload, escalation_level=1),
                })
            if backup_amb is not None:
                backup_payload = self.build_payload(**base, recipient_role="BACKUP_EMS")
                sent.append({
                    "role": "BACKUP_EMS",
                    **self.notify(incident_id, "BACKUP_EMS", backup_amb["phone"],
                                  backup_payload, escalation_level=1),
                })
            return {
                "escalated": True,
                "contact_2": config.CONTACT_2_PHONE,
                "hospital": hosp["name"] if hosp else None,
                "backup_ambulance_id": backup_amb["id"] if backup_amb else None,
                "backup_ambulance_name": backup_amb["name"] if backup_amb else None,
                "notifications": sent,
            }

    # ------------------------------------------------------------------
    # Follow-up escalation: ACK received but no ENROUTE update
    # ------------------------------------------------------------------
    def followup_escalation(self, incident_id, reason="ACK received but no ENROUTE update") -> dict:
        with self._tick_lock:
            with dbmod.write_conn(self.db_path) as conn:
                ctx = self._incident_context(conn, incident_id)
                if ctx is None:
                    return {"escalated": False, "error": f"incident {incident_id} not found"}
                inc, amb, hosp = ctx
                if inc["state"] != "EMS_ACKNOWLEDGED":
                    return {
                        "escalated": False,
                        "reason": f"incident state is {inc['state']}, not EMS_ACKNOWLEDGED",
                    }
                already = conn.execute(
                    "SELECT id FROM event_logs WHERE incident_id = ? AND event_type = 'FOLLOWUP_ESCALATED'",
                    (incident_id,),
                ).fetchone()
                if already is not None:
                    return {"escalated": False, "reason": "follow-up already sent"}
                backup_amb = None
                if inc["backup_ambulance_id"]:
                    backup_amb = conn.execute(
                        "SELECT * FROM ems WHERE id = ?", (inc["backup_ambulance_id"],)
                    ).fetchone()
                if backup_amb is None:
                    amb_result = ambulance_engine.select_ambulance(
                        conn, inc["lat"], inc["lon"], priority=inc["priority"],
                        exclude_ids=[inc["assigned_ambulance_id"]] if inc["assigned_ambulance_id"] else None,
                    )
                    backup_amb = amb_result.get("selected")
                    if backup_amb:
                        conn.execute(
                            "UPDATE incidents SET backup_ambulance_id = ? WHERE incident_id = ?",
                            (backup_amb["id"], incident_id),
                        )
                conn.execute(
                    "UPDATE incidents SET escalation_level = 1, updated_at = ? WHERE incident_id = ?",
                    (utc_now(), incident_id),
                )
                log_event(
                    conn, incident_id, "FOLLOWUP_ESCALATED",
                    f"{reason} after {self.followup_timeout:g}s; sending follow-up to hospital "
                    "and backup ambulance",
                    direction="SYSTEM", status="ALERT", timestamp=utc_now(),
                )

            base = {
                "incident_id": incident_id, "priority": inc["priority"], "regd": inc["regd"],
                "crash_type": inc["crash_type"], "lat": inc["lat"], "lon": inc["lon"],
            }
            sent = []
            if hosp is not None:
                payload = self.build_payload(**base, recipient_role="FOLLOWUP_HOSPITAL")
                sent.append({
                    "role": "FOLLOWUP_HOSPITAL",
                    **self.notify(incident_id, "FOLLOWUP_HOSPITAL", hosp["phone"],
                                  payload, escalation_level=1),
                })
            if backup_amb is not None:
                payload = self.build_payload(**base, recipient_role="FOLLOWUP_BACKUP_EMS")
                sent.append({
                    "role": "FOLLOWUP_BACKUP_EMS",
                    **self.notify(incident_id, "FOLLOWUP_BACKUP_EMS", backup_amb["phone"],
                                  payload, escalation_level=1),
                })
            return {
                "escalated": True,
                "backup_ambulance_id": backup_amb["id"] if backup_amb else None,
                "backup_ambulance_name": backup_amb["name"] if backup_amb else None,
                "notifications": sent,
            }
