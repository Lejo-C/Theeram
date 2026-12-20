"""Automated tests for THEERAM SMS parsing, engines, safety and state machine.

Run:
    python -m unittest discover -s tests -v
"""

import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import analytics
import ambulance_engine
import config
import db as dbmod
import db_init
import hospital_engine
import location_engine
import priority_engine
from coordinator import TheeramSystem
from sms_gateway import SMSGateway
from sms_parser import parse_sms

BASE_TS = "2026-12-20T10:15:00"


def make_sms(severity="SEVERE", crash_type="MOTORCYCLE_CRASH", lat=12.9352,
             lon=77.6245, impact=4.2, regd="KA01AB1234", ts=BASE_TS,
             status="ACTIVE", conf=0.92):
    return (f"THEERAM|{severity}|{crash_type}|{lat}|{lon}|{impact}|{regd}|"
            f"{ts}|{status}|{conf}")


class TheeramTestBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="theeram_test_")
        self.db_path = Path(self.tmpdir) / "test.db"
        db_init.init_db(self.db_path)
        self.gateway = SMSGateway(test_mode=True)
        self.system = TheeramSystem(
            db_path=self.db_path, gateway=self.gateway,
            escalation_timeout=0.35, followup_timeout=0.35,
            poll_interval=0.05, start_scheduler=False,
        )

    def tearDown(self):
        try:
            self.system.escalation.stop()
        finally:
            shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestConfigAndDatabase(TheeramTestBase):
    def test_config_defaults(self):
        self.assertTrue(config.TEST_MODE)
        self.assertEqual(config.BAUD_RATE, 115200)
        self.assertEqual(config.ESCALATION_TIMEOUT_SEC, 120)
        self.assertEqual(config.INITIAL_RADIUS_KM, 5.0)
        self.assertEqual(config.MAX_RADIUS_KM, 25.0)
        self.assertEqual(config.RADIUS_STEP_KM, 5.0)
        self.assertEqual(config.SMS_RETRY_COUNT, 3)
        self.assertTrue(config.TEST_PHONE_NUMBER.startswith("+91"))

    def test_ems_schema_and_seed(self):
        with dbmod.read_conn(self.db_path) as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(ems)").fetchall()]
            self.assertEqual(cols, ["id", "name", "kind", "lat", "lon", "phone", "trauma_level"])
            total = conn.execute("SELECT COUNT(*) FROM ems").fetchone()[0]
            self.assertGreaterEqual(total, 15)
            hospitals = conn.execute(
                "SELECT COUNT(*) FROM ems WHERE kind='hospital' AND trauma_level BETWEEN 1 AND 3"
            ).fetchone()[0]
            ambulances = conn.execute("SELECT COUNT(*) FROM ems WHERE kind='ambulance'").fetchone()[0]
            self.assertGreater(hospitals, 0)
            self.assertGreater(ambulances, 0)
            # All facilities inside Bengaluru bounds with realistic coordinates.
            for row in conn.execute("SELECT lat, lon FROM ems").fetchall():
                self.assertTrue(location_engine.in_bengaluru(row["lat"], row["lon"]))
            # Every ambulance has separate availability tracking.
            statuses = conn.execute("SELECT status FROM ambulance_status").fetchall()
            self.assertEqual(len(statuses), ambulances)
            self.assertTrue(all(r["status"] in config.AMBULANCE_STATUSES for r in statuses))

    def test_required_tables_exist(self):
        with dbmod.read_conn(self.db_path) as conn:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
        for table in ("ems", "ambulance_status", "incidents", "victims", "event_logs",
                      "rejected_messages", "pending_queue", "contact_stats", "notifications"):
            self.assertIn(table, names)


class TestLocationEngine(unittest.TestCase):
    def test_haversine_known_distance(self):
        # Koramangala to Indiranagar is roughly 5 to 6 km straight line.
        d = location_engine.haversine_km(12.9352, 77.6245, 12.9784, 77.6408)
        self.assertGreater(d, 4.5)
        self.assertLess(d, 6.5)
        self.assertEqual(location_engine.haversine_km(12.9, 77.6, 12.9, 77.6), 0.0)

    def test_road_distance_and_eta_separate(self):
        straight = 10.0
        road = location_engine.estimate_road_distance_km(straight)
        eta = location_engine.estimate_eta_minutes(straight)
        self.assertAlmostEqual(road, 13.5, places=2)
        self.assertAlmostEqual(eta, 27.0, places=1)
        self.assertNotAlmostEqual(straight, eta)

    def test_coordinate_validation(self):
        self.assertFalse(location_engine.validate_coordinates(0, 0)[0])
        self.assertFalse(location_engine.validate_coordinates(91, 77)[0])
        self.assertFalse(location_engine.validate_coordinates(12.9, 181)[0])
        self.assertFalse(location_engine.validate_coordinates("abc", 77)[0])
        self.assertTrue(location_engine.validate_coordinates(12.9, 77.6)[0])

    def test_location_confidence_statuses(self):
        high = location_engine.assess_location(12.9352, 77.6245, 0.92)
        self.assertEqual(high["status"], "HIGH")
        medium = location_engine.assess_location(12.9352, 77.6245, 0.6)
        self.assertEqual(medium["status"], "MEDIUM")
        low = location_engine.assess_location(12.9352, 77.6245, 0.2)
        self.assertEqual(low["status"], "LOW_SUSPICIOUS")
        zero = location_engine.assess_location(0, 0, 0.9)
        self.assertEqual(zero["status"], "LOW_SUSPICIOUS")
        fallback = location_engine.assess_location(0, 0, 0.9, last_valid=(12.93, 77.62))
        self.assertEqual(fallback["status"], "FALLBACK_LAST_VALID")
        self.assertEqual((fallback["lat"], fallback["lon"]), (12.93, 77.62))


class TestLocationInPipeline(TheeramTestBase):
    def test_fallback_last_valid_in_pipeline(self):
        first = self.system.process_sms(make_sms(regd="KA10AA1111"))
        self.assertEqual(first["location"]["status"], "HIGH")
        # Valid coordinates but outside Bengaluru service area -> fallback.
        outside = make_sms(lat=28.6139, lon=77.2090, regd="KA10BB2222", ts="2026-12-20T10:16:00")
        second = self.system.process_sms(outside)
        self.assertTrue(second["accepted"])
        self.assertEqual(second["location"]["status"], "FALLBACK_LAST_VALID")
        self.assertAlmostEqual(second["location"]["lat"], 12.9352, places=3)


class TestSMSParser(TheeramTestBase):
    def test_valid_sms_parsing(self):
        res = parse_sms(make_sms())
        self.assertTrue(res["ok"])
        data = res["data"]
        self.assertEqual(data["severity"], "SEVERE")
        self.assertEqual(data["crash_type"], "MOTORCYCLE_CRASH")
        self.assertAlmostEqual(data["lat"], 12.9352)
        self.assertAlmostEqual(data["lon"], 77.6245)
        self.assertAlmostEqual(data["impact"], 4.2)
        self.assertEqual(data["regd"], "KA01AB1234")
        self.assertEqual(data["sms_timestamp"], BASE_TS)
        self.assertEqual(data["status"], "ACTIVE")
        self.assertAlmostEqual(data["sensor_confidence"], 0.92)

    def test_malformed_sms_cases(self):
        cases = {
            "wrong prefix": "EMERGENCY|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE|0.9",
            "9 fields": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE",
            "11 fields": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE|0.9|X",
            "empty": "",
            "whitespace": "   ",
            "non-numeric impact": "THEERAM|SEVERE|CRASH|12.93|77.62|abc|KA01|T|ACTIVE|0.9",
            "non-numeric confidence": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE|xyz",
            "lat out of range": "THEERAM|SEVERE|CRASH|95|77.62|4.2|KA01|T|ACTIVE|0.9",
            "lon out of range": "THEERAM|SEVERE|CRASH|12.93|200|4.2|KA01|T|ACTIVE|0.9",
            "missing lat": "THEERAM|SEVERE|CRASH||77.62|4.2|KA01|T|ACTIVE|0.9",
            "missing lon": "THEERAM|SEVERE|CRASH|12.93||4.2|KA01|T|ACTIVE|0.9",
            "zero coords": "THEERAM|SEVERE|CRASH|0|0|4.2|KA01|T|ACTIVE|0.9",
            "negative impact": "THEERAM|SEVERE|CRASH|12.93|77.62|-2|KA01|T|ACTIVE|0.9",
            "huge confidence": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE|999",
            "corrupted char": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA\x07|T|ACTIVE|0.9",
            "missing regd": "THEERAM|SEVERE|CRASH|12.93|77.62|4.2||T|ACTIVE|0.9",
        }
        for label, raw in cases.items():
            with self.subTest(label=label):
                res = parse_sms(raw)
                self.assertFalse(res["ok"], f"{label} should be rejected")
                self.assertTrue(res["reason"])

    def test_rejected_messages_are_logged_with_timestamp(self):
        bad = ["", "BAD|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE|0.9",
               "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01|T|ACTIVE"]
        for raw in bad:
            res = self.system.process_sms(raw)
            self.assertFalse(res["accepted"])
        rejected = self.system.list_rejected()
        self.assertEqual(len(rejected), len(bad))
        for row in rejected:
            self.assertTrue(row["received_at"])
            self.assertTrue(row["reason"])
        events = [e for e in self.system.list_events() if e["event_type"] == "REJECTED_SMS"]
        self.assertEqual(len(events), len(bad))
        # Server still handles a valid SMS after bad input.
        ok = self.system.process_sms(make_sms(regd="KA11CC3333"))
        self.assertTrue(ok["accepted"])
        self.assertEqual(ok["status"], "NEW_INCIDENT")


class TestPriorityEngine(unittest.TestCase):
    def test_classifications(self):
        critical = priority_engine.classify_priority("SEVERE", 4.5, "ACTIVE", 0.92)
        self.assertEqual(critical["priority"], "CRITICAL")
        high = priority_engine.classify_priority("HIGH", 2.0, "ACTIVE", 0.8)
        self.assertEqual(high["priority"], "HIGH")
        medium = priority_engine.classify_priority("MINOR", 0.5, "ACTIVE", 0.6)
        self.assertEqual(medium["priority"], "MEDIUM")
        low_conf = priority_engine.classify_priority("SEVERE", 4.5, "ACTIVE", 0.2)
        self.assertEqual(low_conf["priority"], "VERIFICATION REQUIRED")
        cancelled = priority_engine.classify_priority("SEVERE", 4.5, "CANCEL", 0.95)
        self.assertEqual(cancelled["priority"], "VERIFICATION REQUIRED")

    def test_priority_is_fast_and_non_blocking(self):
        start = time.perf_counter()
        for _ in range(200):
            priority_engine.classify_priority("SEVERE", 4.2, "ACTIVE", 0.9)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        # 200 calls must stay far below a blocking threshold (> 500 ms would fail).
        self.assertLess(elapsed_ms, 500.0)


class TestPriorityInPipeline(TheeramTestBase):
    def test_priority_fast_in_pipeline(self):
        result = self.system.process_sms(make_sms())
        self.assertEqual(result["priority"], "CRITICAL")
        self.assertLess(result["priority_elapsed_ms"], 100.0)
        self.assertEqual(result["state"], "EMS_NOTIFIED")


class TestAmbulanceEngine(TheeramTestBase):
    def test_busy_closer_vs_available_farther_vs_unknown(self):
        lat, lon = 12.9500, 77.6300
        with dbmod.read_conn(self.db_path) as conn:
            ambs = conn.execute(
                "SELECT e.id, e.name, e.lat, e.lon FROM ems e "
                "JOIN ambulance_status s ON s.ems_id = e.id WHERE e.kind='ambulance'"
            ).fetchall()
        ranked = sorted(ambs, key=lambda a: location_engine.haversine_km(lat, lon, a["lat"], a["lon"]))
        busy_a, unknown_c, available_b = ranked[0], ranked[1], ranked[2]
        for a in ambs:
            self.system.set_ambulance_status(a["id"], "BUSY")
        self.system.set_ambulance_status(available_b["id"], "AVAILABLE")
        with dbmod.write_conn(self.db_path) as conn:
            conn.execute("DELETE FROM ambulance_status WHERE ems_id = ?", (unknown_c["id"],))
        with dbmod.read_conn(self.db_path) as conn:
            res = ambulance_engine.select_ambulance(conn, lat, lon, priority="HIGH")
        self.assertIsNotNone(res["selected"])
        self.assertEqual(res["selected"]["id"], available_b["id"])
        self.assertEqual(res["selected"]["availability_status"], "AVAILABLE")
        self.assertFalse(res["selected"]["availability_verified"] is False)

    def test_never_selects_busy_when_available_exists_farther(self):
        lat, lon = 12.9352, 77.6245
        with dbmod.read_conn(self.db_path) as conn:
            ambs = conn.execute(
                "SELECT e.id, e.lat, e.lon FROM ems e "
                "JOIN ambulance_status s ON s.ems_id = e.id WHERE e.kind='ambulance'"
            ).fetchall()
        ranked = sorted(ambs, key=lambda a: location_engine.haversine_km(lat, lon, a["lat"], a["lon"]))
        closest = ranked[0]
        self.system.set_ambulance_status(closest["id"], "ENROUTE")
        with dbmod.read_conn(self.db_path) as conn:
            res = ambulance_engine.select_ambulance(conn, lat, lon, priority="CRITICAL")
        self.assertIsNotNone(res["selected"])
        self.assertNotEqual(res["selected"]["id"], closest["id"])

    def test_radius_expansion(self):
        lat, lon = 12.9352, 77.6245
        with dbmod.read_conn(self.db_path) as conn:
            ambs = conn.execute("SELECT id, lat, lon FROM ems WHERE kind='ambulance'").fetchall()
        for a in ambs:
            if location_engine.haversine_km(lat, lon, a["lat"], a["lon"]) <= config.INITIAL_RADIUS_KM:
                self.system.set_ambulance_status(a["id"], "BUSY")
        with dbmod.read_conn(self.db_path) as conn:
            res = ambulance_engine.select_ambulance(conn, lat, lon, priority="HIGH")
        self.assertIsNotNone(res["selected"])
        self.assertTrue(res["radius_expanded"])
        self.assertGreater(res["radius_used_km"], config.INITIAL_RADIUS_KM)
        self.assertLessEqual(res["radius_used_km"], config.MAX_RADIUS_KM)
        self.assertGreater(res["selected"]["straight_km"], config.INITIAL_RADIUS_KM)

    def test_radius_expansion_stepwise_to_max(self):
        lat, lon = 12.9352, 77.6245
        with dbmod.write_conn(self.db_path) as conn:
            conn.execute("UPDATE ambulance_status SET status='BUSY'")
        with dbmod.read_conn(self.db_path) as conn:
            res = ambulance_engine.select_ambulance(conn, lat, lon, priority="HIGH")
        self.assertIsNone(res["selected"])
        self.assertEqual(res["radius_used_km"], config.MAX_RADIUS_KM)
        self.assertTrue(res["radius_expanded"])


class TestHospitalEngine(TheeramTestBase):
    def _prepare_hospitals(self, specs):
        """Close seeded hospitals once, then add synthetic hospitals."""
        with dbmod.write_conn(self.db_path) as conn:
            conn.execute("UPDATE hospital_status SET status='CLOSED'")
            ids = []
            for name, lat, lon, level in specs:
                conn.execute(
                    "INSERT INTO ems (name, kind, lat, lon, phone, trauma_level) "
                    "VALUES (?, 'hospital', ?, ?, ?, ?)",
                    (name, lat, lon, "+910000004000", level),
                )
                hid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO hospital_status (ems_id, status, verified, last_updated) "
                    "VALUES (?, 'AVAILABLE', 1, ?)",
                    (hid, dbmod.utc_now()),
                )
                ids.append(hid)
            return ids

    def test_higher_trauma_farther_wins_and_backup_returned(self):
        lat, lon = 12.8800, 77.7000
        low_id, high_id = self._prepare_hospitals([
            ("Low Trauma Clinic", lat + 0.027, lon, 3),   # ~3 km
            ("High Trauma Center", lat + 0.045, lon, 1),  # ~5 km
        ])
        with dbmod.read_conn(self.db_path) as conn:
            res = hospital_engine.select_hospital(conn, lat, lon, priority="CRITICAL")
        self.assertEqual(res["primary"]["id"], high_id)
        self.assertEqual(res["backup"]["id"], low_id)
        self.assertGreater(res["primary"]["straight_km"], res["backup"]["straight_km"])
        self.assertEqual(res["required_trauma_level"], 1)

    def test_closer_lower_trauma_can_win_for_low_priority(self):
        lat, lon = 12.8800, 77.7000
        low_id, high_id = self._prepare_hospitals([
            ("Low Trauma Clinic", lat + 0.027, lon, 3),
            ("High Trauma Center", lat + 0.045, lon, 1),
        ])
        with dbmod.read_conn(self.db_path) as conn:
            res = hospital_engine.select_hospital(conn, lat, lon, priority="MEDIUM")
        # With required trauma level 2, level 3 still gets a capability penalty.
        self.assertIn(res["primary"]["id"], (high_id, low_id))
        self.assertIsNotNone(res["backup"])
        self.assertEqual(len({res["primary"]["id"], res["backup"]["id"]}), 2)


class TestIncidentLifecycle(TheeramTestBase):
    def test_ack_only_sets_acknowledged(self):
        res = self.system.process_sms(make_sms())
        iid = res["incident_id"]
        self.assertEqual(res["state"], "EMS_NOTIFIED")
        ack = self.system.ack_incident(iid)
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["state"], "EMS_ACKNOWLEDGED")
        detail = self.system.get_incident_detail(iid)
        self.assertEqual(detail["incident"]["state"], "EMS_ACKNOWLEDGED")
        self.assertEqual(detail["ambulance"]["ambulance_status"], "BUSY")
        # ACK again is idempotent and does not advance state.
        again = self.system.ack_incident(iid)
        self.assertTrue(again["ok"])
        self.assertEqual(self.system.get_incident_detail(iid)["incident"]["state"], "EMS_ACKNOWLEDGED")

    def test_state_machine_no_skipping(self):
        res = self.system.process_sms(make_sms())
        iid = res["incident_id"]
        # Cannot jump from EMS_NOTIFIED to ENROUTE or ARRIVED without ACK.
        bad = self.system.advance_incident(iid, "ENROUTE")
        self.assertFalse(bad["ok"])
        bad2 = self.system.advance_incident(iid, "ARRIVED")
        self.assertFalse(bad2["ok"])
        self.assertTrue(self.system.ack_incident(iid)["ok"])
        self.assertTrue(self.system.advance_incident(iid, "ENROUTE")["ok"])
        self.assertFalse(self.system.advance_incident(iid, "INCIDENT_CLOSED")["ok"])
        self.assertTrue(self.system.advance_incident(iid, "ARRIVED")["ok"])
        self.assertTrue(self.system.advance_incident(iid, "INCIDENT_CLOSED")["ok"])
        detail = self.system.get_incident_detail(iid)
        self.assertEqual(detail["incident"]["state"], "INCIDENT_CLOSED")
        self.assertEqual(detail["ambulance"]["ambulance_status"], "AVAILABLE")

    def test_full_event_trail(self):
        res = self.system.process_sms(make_sms(regd="KA12DD4444"))
        iid = res["incident_id"]
        self.system.ack_incident(iid)
        self.system.advance_incident(iid, "ENROUTE")
        self.system.advance_incident(iid, "ARRIVED")
        detail = self.system.get_incident_detail(iid)
        types = [e["event_type"] for e in detail["events"]]
        for expected in ("ALERT_RECEIVED", "EMS_NOTIFIED", "EMS_ACKNOWLEDGED", "ENROUTE", "ARRIVED"):
            self.assertIn(expected, types)
        for ev in detail["events"]:
            self.assertTrue(ev["timestamp"])

    def test_duplicate_altered_and_multi_victim(self):
        sms = make_sms(regd="KA13EE5555")
        first = self.system.process_sms(sms)
        iid = first["incident_id"]
        dup = self.system.process_sms(sms)
        self.assertEqual(dup["status"], "DUPLICATE")
        self.assertEqual(dup["incident_id"], iid)
        altered = self.system.process_sms(make_sms(regd="KA13EE5555", impact=9.0))
        self.assertEqual(altered["status"], "ALTERED_REPEAT")
        self.assertEqual(altered["incident_id"], iid)
        victim2 = self.system.process_sms(
            make_sms(regd="KA13EE5555", ts="2026-12-20T10:17:00", severity="MODERATE", impact=1.8)
        )
        self.assertEqual(victim2["status"], "MULTI_VICTIM_ADDED")
        self.assertEqual(victim2["incident_id"], iid)
        with dbmod.read_conn(self.db_path) as conn:
            incidents = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
            victims = conn.execute(
                "SELECT COUNT(*) FROM victims WHERE incident_id = ?", (iid,)
            ).fetchone()[0]
            inc = conn.execute(
                "SELECT incoming_count, priority FROM incidents WHERE incident_id = ?", (iid,)
            ).fetchone()
        self.assertEqual(incidents, 1)
        self.assertEqual(victims, 2)
        self.assertEqual(inc["incoming_count"], 4)
        # Original incident priority is not overwritten by the altered repeat.
        self.assertEqual(inc["priority"], "CRITICAL")

    def test_proximity_merge_different_regd(self):
        first = self.system.process_sms(make_sms(regd="KA14FF6666"))
        second = self.system.process_sms(
            make_sms(regd="KA14GG7777", lat=12.9353, lon=77.6246, ts="2026-12-20T10:15:30")
        )
        self.assertEqual(second["status"], "MULTI_VICTIM_ADDED")
        self.assertEqual(second["incident_id"], first["incident_id"])
        detail = self.system.get_incident_detail(first["incident_id"])
        self.assertEqual(len(detail["victims"]), 2)

    def test_manual_add_victim_and_victim_status_progression(self):
        res = self.system.process_sms(make_sms())
        iid = res["incident_id"]
        added = self.system.add_victim(iid, status="ALERTED", severity="HIGH", notes="pillion rider")
        self.assertTrue(added["ok"])
        self.system.ack_incident(iid)
        self.system.advance_incident(iid, "ENROUTE")
        self.system.advance_incident(iid, "ARRIVED")
        detail = self.system.get_incident_detail(iid)
        self.assertEqual(len(detail["victims"]), 2)
        self.assertTrue(all(v["status"] == "RESCUED" for v in detail["victims"]))


class TestEscalationAndQueue(TheeramTestBase):
    def test_timeout_escalation_and_no_duplicate_spam(self):
        res = self.system.process_sms(make_sms(regd="KA15HH8888"))
        iid = res["incident_id"]
        primary_id = res["ambulance"]["selected"]["id"]
        # Not due yet.
        self.assertEqual(self.system.escalation.process_due(), [])
        time.sleep(0.45)
        executed = self.system.escalation.process_due()
        self.assertTrue(any(e["type"] == "NO_ACK_ESCALATION" for e in executed))
        detail = self.system.get_incident_detail(iid)
        self.assertEqual(detail["incident"]["state"], "EMS_NOTIFIED")
        self.assertEqual(detail["incident"]["escalation_level"], 1)
        roles = {n["recipient_role"] for n in detail["notifications"]}
        self.assertTrue({"PRIMARY_EMS", "CONTACT_2", "HOSPITAL", "BACKUP_EMS"}.issubset(roles))
        self.assertIsNotNone(detail["backup_ambulance"])
        self.assertNotEqual(detail["backup_ambulance"]["id"], primary_id)
        self.assertEqual(detail["incident"]["backup_ambulance_id"], detail["backup_ambulance"]["id"])
        # Primary notification marked missed.
        primary = [n for n in detail["notifications"] if n["recipient_role"] == "PRIMARY_EMS"][0]
        self.assertEqual(primary["status"], "MISSED")
        # Second scan must not resend.
        time.sleep(0.45)
        second = self.system.escalation.process_due()
        self.assertEqual(second, [])
        again = self.system.escalate_incident(iid)
        self.assertFalse(again["escalated"])
        detail = self.system.get_incident_detail(iid)
        esc_notifs = [n for n in detail["notifications"] if n["escalation_level"] == 1]
        self.assertEqual(len(esc_notifs), 3)

    def test_all_notifications_redirected_to_test_number(self):
        res = self.system.process_sms(make_sms(regd="KA16JJ9999"))
        time.sleep(0.45)
        self.system.escalation.process_due()
        detail = self.system.get_incident_detail(res["incident_id"])
        self.assertGreaterEqual(len(detail["notifications"]), 4)
        for n in detail["notifications"]:
            self.assertEqual(n["actual_phone"], config.TEST_PHONE_NUMBER)
            self.assertNotEqual(n["recipient_phone"], config.TEST_PHONE_NUMBER)
        # Gateway sent log only contains the test number.
        self.assertTrue(self.gateway.sent_log)
        self.assertTrue(all(entry["to"] == config.TEST_PHONE_NUMBER for entry in self.gateway.sent_log))

    def test_ack_cancels_escalation(self):
        res = self.system.process_sms(make_sms(regd="KA17KK0001"))
        iid = res["incident_id"]
        self.system.ack_incident(iid)
        time.sleep(0.45)
        # Follow-up timeout requires followup_timeout after ACK; state is EMS_ACKNOWLEDGED.
        executed = self.system.escalation.process_due()
        types = [e["type"] for e in executed]
        self.assertNotIn("NO_ACK_ESCALATION", types)

    def test_followup_escalation_after_ack_without_enroute(self):
        res = self.system.process_sms(make_sms(regd="KA18LL1111"))
        iid = res["incident_id"]
        self.system.ack_incident(iid)
        time.sleep(0.45)
        executed = self.system.escalation.process_due()
        self.assertTrue(any(e["type"] == "FOLLOWUP_ESCALATION" for e in executed))
        detail = self.system.get_incident_detail(iid)
        roles = {n["recipient_role"] for n in detail["notifications"]}
        self.assertIn("FOLLOWUP_HOSPITAL", roles)
        self.assertIn("FOLLOWUP_BACKUP_EMS", roles)
        self.assertEqual(detail["incident"]["state"], "EMS_ACKNOWLEDGED")
        # No duplicate follow-up.
        time.sleep(0.45)
        self.assertEqual(self.system.escalation.process_due(), [])

    def test_dead_zone_pending_queue_and_recovery(self):
        self.gateway.set_online(False)
        sms = make_sms(regd="KA19MM2222")
        res = self.system.process_sms(sms)
        iid = res["incident_id"]
        self.assertFalse(res["notification"]["ok"])
        self.assertEqual(res["notification"]["status"], "PENDING")
        pending = [p for p in self.system.list_pending() if p["incident_id"] == iid]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], "PENDING")
        # Duplicate while offline must not add new incident or pending row.
        dup = self.system.process_sms(sms)
        self.assertEqual(dup["status"], "DUPLICATE")
        self.assertEqual(len([p for p in self.system.list_pending() if p["incident_id"] == iid]), 1)
        # Retry while still offline fails, keeps row PENDING.
        r1 = self.system.retry_pending()
        self.assertEqual(r1["sent"], 0)
        self.assertGreaterEqual(r1["failed"], 1)
        row = [p for p in self.system.list_pending() if p["incident_id"] == iid][0]
        self.assertEqual(row["status"], "PENDING")
        self.assertEqual(row["retries"], 1)
        # Restore link and retry.
        self.gateway.set_online(True)
        r2 = self.system.retry_pending()
        self.assertGreaterEqual(r2["sent"], 1)
        row = [p for p in self.system.list_pending() if p["incident_id"] == iid][0]
        self.assertEqual(row["status"], "SENT")
        with dbmod.read_conn(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 1)
            inc = conn.execute("SELECT incoming_count FROM incidents WHERE incident_id = ?", (iid,)).fetchone()
        self.assertEqual(inc["incoming_count"], 2)
        # Nothing left to retry.
        self.assertEqual(self.system.retry_pending()["attempted"], 0)
        # Notification linked to the queue row is marked SENT.
        detail = self.system.get_incident_detail(iid)
        self.assertEqual(detail["notifications"][0]["status"], "SENT")

    def test_dead_zone_exhausts_retries(self):
        self.gateway.set_online(False)
        res = self.system.process_sms(make_sms(regd="KA20NN3333"))
        iid = res["incident_id"]
        for _ in range(config.SMS_RETRY_COUNT):
            self.system.retry_pending()
        row = [p for p in self.system.list_pending() if p["incident_id"] == iid][0]
        self.assertEqual(row["status"], "DEAD")
        self.assertEqual(row["retries"], config.SMS_RETRY_COUNT)

    def test_contact_reliability_metrics(self):
        with dbmod.write_conn(self.db_path) as conn:
            phone = "+910000009999"
            analytics.record_notification_sent(conn, phone)
            analytics.record_notification_sent(conn, phone)
            analytics.record_ack(conn, phone, 10.0)
            analytics.record_missed(conn, phone)
            row = conn.execute("SELECT * FROM contact_stats WHERE phone = ?", (phone,)).fetchone()
        self.assertEqual(row["total_sent"], 2)
        self.assertEqual(row["total_acked"], 1)
        self.assertEqual(row["total_missed"], 1)
        self.assertAlmostEqual(row["avg_ack_seconds"], 10.0, places=2)
        expected = analytics.compute_reliability(2, 1, 10.0, 1, 0)
        self.assertAlmostEqual(row["reliability_score"], expected, places=1)
        # More ACKs raise the score, misses lower it.
        with dbmod.write_conn(self.db_path) as conn:
            analytics.record_ack(conn, phone, 5.0)
            improved = conn.execute(
                "SELECT reliability_score FROM contact_stats WHERE phone = ?", (phone,)
            ).fetchone()["reliability_score"]
        self.assertGreater(improved, expected)
        report = [c for c in self.system.contacts_report() if c["phone"] == phone]
        self.assertEqual(len(report), 1)

    def test_escalation_updates_contact_stats_after_timeout(self):
        res = self.system.process_sms(make_sms(regd="KA21PP4444"))
        primary_phone = res["ambulance"]["selected"]["phone"]
        time.sleep(0.45)
        self.system.escalation.process_due()
        report = {c["phone"]: c for c in self.system.contacts_report()}
        self.assertIn(primary_phone, report)
        self.assertEqual(report[primary_phone]["total_missed"], 1)
        self.assertIn(config.CONTACT_2_PHONE, report)


class TestAnalyticsAndDisplay(TheeramTestBase):
    def test_distance_and_eta_are_separate(self):
        res = self.system.process_sms(make_sms(regd="KA22QQ5555", lat=12.9450, lon=77.6100))
        detail = self.system.get_incident_detail(res["incident_id"])
        amb = detail["ambulance"]
        self.assertIn("straight_km", amb)
        self.assertIn("eta_min", amb)
        self.assertNotEqual(amb["straight_km"], amb["eta_min"])
        self.assertAlmostEqual(amb["road_km"], round(amb["straight_km"] * config.ROAD_MULTIPLIER, 3), places=2)
        self.assertAlmostEqual(
            amb["eta_min"], round(amb["road_km"] / config.AVG_SPEED_KMH * 60.0, 1), places=1
        )
        # Dispatch decision values are stored on the incident row as well.
        inc = detail["incident"]
        self.assertAlmostEqual(inc["ambulance_straight_km"], amb["straight_km"], places=3)
        self.assertAlmostEqual(inc["ambulance_eta_min"], amb["eta_min"], places=1)
        self.assertIsNotNone(inc["hospital_straight_km"])
        self.assertIsNotNone(inc["hospital_eta_min"])
        self.assertNotEqual(inc["hospital_straight_km"], inc["hospital_eta_min"])

    def test_response_metrics(self):
        res = self.system.process_sms(make_sms(regd="KA23RR6666"))
        iid = res["incident_id"]
        self.system.ack_incident(iid)
        self.system.advance_incident(iid, "ENROUTE")
        self.system.advance_incident(iid, "ARRIVED")
        metrics = self.system.response_metrics()
        self.assertEqual(metrics["total_incidents"], 1)
        self.assertEqual(metrics["priority_counts"].get("CRITICAL"), 1)
        self.assertIsNotNone(metrics["avg_time_to_ack_seconds"])
        self.assertIsNotNone(metrics["avg_time_to_arrived_seconds"])
        self.assertEqual(metrics["state_counts"].get("ARRIVED"), 1)

    def test_coverage_gap_report(self):
        report = self.system.coverage_report()
        self.assertIn("summary", report)
        self.assertIn("zones", report)
        self.assertGreater(report["summary"]["facilities"]["ambulances"], 0)
        self.assertGreater(report["summary"]["facilities"]["trauma_hospitals_level_1_2"], 0)
        for zone in report["zones"][:5]:
            self.assertTrue(zone["flags"])
            self.assertIn("risk_score", zone)
            self.assertGreater(zone["nearest_ambulance_km"], 0)

    def test_test_mode_redirect_cannot_be_bypassed_by_recipient(self):
        # Even if a caller passes a fake "real" hospital number, TEST_MODE redirects.
        res = self.system.escalation.notify(
            self.system.process_sms(make_sms(regd="KA24SS7777"))["incident_id"],
            "TEST_DIRECT", "+91108", "payload", escalation_level=5,
        )
        self.assertTrue(res["ok"])
        with dbmod.read_conn(self.db_path) as conn:
            notif = conn.execute(
                "SELECT actual_phone FROM notifications WHERE id = ?", (res["notification_id"],)
            ).fetchone()
        self.assertEqual(notif["actual_phone"], config.TEST_PHONE_NUMBER)

    def test_gateway_without_serial_port(self):
        gw = SMSGateway(test_mode=False, serial_port="COM_NO_SUCH_PORT")
        self.assertFalse(gw.serial_connected)
        gw.set_online(True)
        out = gw.send_sms("+91108", "test payload")
        self.assertTrue(out["ok"])  # simulation fallback, no crash
        gw.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
