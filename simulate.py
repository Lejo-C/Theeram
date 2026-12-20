"""THEERAM end-to-end simulation of all major flows.

Usage:
    python simulate.py                      # run all 9 scenarios on a temp DB
    python simulate.py --scenario 2         # run one scenario
    python simulate.py --timeout 0.5        # short escalation timeout for demos
    python simulate.py --list               # list scenarios

The default escalation timeout in config.py stays 120 seconds. simulate.py
uses a short override so automated runs stay fast.
"""

import argparse
import shutil
import sys
import tempfile
import time
from pathlib import Path

import config
import db as dbmod
import db_init
from coordinator import TheeramSystem
from sms_gateway import SMSGateway

BASE_TS = "2026-12-20T10:15:00"


def make_sms(severity="SEVERE", crash_type="MOTORCYCLE_CRASH", lat=12.9352,
             lon=77.6245, impact=4.2, regd="KA01AB1234", ts=BASE_TS,
             status="ACTIVE", conf=0.92):
    return (f"THEERAM|{severity}|{crash_type}|{lat}|{lon}|{impact}|{regd}|"
            f"{ts}|{status}|{conf}")


class Runner:
    def __init__(self, timeout=0.6, db_path=None):
        self.timeout = timeout
        self.db_path = db_path
        self.tmpdir = None
        self.counter = 0

    def new_system(self, name="sim", start_scheduler=False, gateway=None, **kwargs):
        if self.db_path:
            path = Path(self.db_path)
            if not path.exists():
                db_init.init_db(path)
        else:
            if self.tmpdir is None:
                self.tmpdir = tempfile.mkdtemp(prefix="theeram_sim_")
            self.counter += 1
            path = Path(self.tmpdir) / f"{name}_{self.counter}.db"
            db_init.init_db(path)
        gw = gateway or SMSGateway(test_mode=True)
        return TheeramSystem(
            db_path=path, gateway=gw, escalation_timeout=self.timeout,
            followup_timeout=self.timeout, poll_interval=0.05,
            start_scheduler=start_scheduler, **kwargs,
        )

    def cleanup(self):
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None


def wait_for(predicate, timeout=4.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


def step(text):
    print(f"    -> {text}")


def show_events(system, incident_id, limit=12):
    events = list(reversed(system.list_events(incident_id=incident_id, limit=limit)))
    for ev in events:
        print(f"       [{ev['timestamp'][11:23]}] {ev['event_type']}: {ev['message'][:110]}")


# ---------------------------------------------------------------------------
# Scenario 1: happy path
# ---------------------------------------------------------------------------
def scenario_1(runner):
    print("\n[Scenario 1] Successful dispatch -> ACK -> ENROUTE -> ARRIVED -> INCIDENT_CLOSED")
    system = runner.new_system("s1")
    sms = make_sms(severity="SEVERE", impact=4.2, regd="KA01AB1234", lat=12.9328, lon=77.6272)
    result = system.process_sms(sms)
    assert result["accepted"] and result["status"] == "NEW_INCIDENT", result
    iid = result["incident_id"]
    step(f"Incident {iid} created, priority {result['priority']} (score {result['priority_score']})")
    step(f"Ambulance: {result['ambulance']['selected']['name']} "
         f"(ETA {result['ambulance']['selected']['eta_min']} min, "
         f"straight {result['ambulance']['selected']['straight_km']} km)")
    step(f"Primary hospital: {result['hospital']['primary']['name']} "
         f"(trauma {result['hospital']['primary']['trauma_level']}); "
         f"backup: {result['hospital']['backup']['name']}")
    step(f"State: {result['state']}; notification status {result['notification']['status']} "
         f"to {result['notification']['actual_phone']}")
    assert result["state"] == "EMS_NOTIFIED"

    ack = system.ack_incident(iid)
    assert ack["ok"] and ack["state"] == "EMS_ACKNOWLEDGED", ack
    step(f"ACK received after {ack['ack_seconds']}s -> state {ack['state']}")
    detail = system.get_incident_detail(iid)
    assert detail["ambulance"]["ambulance_status"] == "BUSY", "ACK must not change ambulance to ENROUTE"

    for target in ("ENROUTE", "ARRIVED", "INCIDENT_CLOSED"):
        res = system.advance_incident(iid, target)
        assert res["ok"], res
        step(f"State -> {res['state']}")
    detail = system.get_incident_detail(iid)
    assert detail["ambulance"]["ambulance_status"] == "AVAILABLE", "ambulance released after close"
    step(f"Ambulance released: {detail['ambulance']['ambulance_status']}")
    show_events(system, iid)
    print("    PASS Scenario 1")


# ---------------------------------------------------------------------------
# Scenario 2: failed ACK -> timeout escalation
# ---------------------------------------------------------------------------
def scenario_2(runner):
    print("\n[Scenario 2] Failed ACK -> timeout escalation to Contact 2, hospital and backup ambulance")
    system = runner.new_system("s2", start_scheduler=True)
    sms = make_sms(severity="SEVERE", impact=4.5, regd="KA02CD5678",
                   lat=12.9352, lon=77.6245)
    result = system.process_sms(sms)
    assert result["accepted"] and result["status"] == "NEW_INCIDENT", result
    iid = result["incident_id"]
    primary = result["ambulance"]["selected"]
    step(f"Incident {iid} dispatched to {primary['name']}; timeout override {runner.timeout}s")

    def escalated():
        with dbmod.read_conn(system.db_path) as conn:
            inc = conn.execute("SELECT * FROM incidents WHERE incident_id = ?", (iid,)).fetchone()
            if inc and inc["escalation_level"] >= 1:
                rows = conn.execute(
                    "SELECT recipient_role, recipient_phone, actual_phone, status, escalation_level "
                    "FROM notifications WHERE incident_id = ? AND escalation_level = 1 ORDER BY id",
                    (iid,),
                ).fetchall()
                if len(rows) >= 3:
                    return rows
        return None

    rows = wait_for(escalated, timeout=4.0)
    assert rows, "escalation did not fire before wait timeout"
    roles = [r["recipient_role"] for r in rows]
    step(f"Escalation fired. Notifications: {roles}")
    assert set(roles) == {"CONTACT_2", "HOSPITAL", "BACKUP_EMS"}, roles
    for r in rows:
        assert r["actual_phone"] == config.TEST_PHONE_NUMBER, "TEST_MODE redirect failed"
    detail = system.get_incident_detail(iid)
    assert detail["incident"]["state"] == "EMS_NOTIFIED"
    assert detail["incident"]["escalation_level"] == 1
    assert detail["backup_ambulance"]["id"] != primary["id"]
    step(f"Backup ambulance: {detail['backup_ambulance']['name']}")
    step(f"Hospital notified: {detail['primary_hospital']['name']}")
    contact2 = [e for e in system.contacts_report() if e["phone"] == config.CONTACT_2_PHONE]
    assert contact2 and contact2[0]["total_sent"] >= 1

    # Duplicate suppression: wait another timeout, then force a scan.
    time.sleep(runner.timeout + 0.3)
    system.escalation.process_due()
    with dbmod.read_conn(system.db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE incident_id = ? AND escalation_level = 1",
            (iid,),
        ).fetchone()[0]
    assert count == 3, f"duplicate escalation notifications detected: {count}"
    step(f"After another timeout window, escalation notifications still {count} (no spam)")
    show_events(system, iid)
    system.escalation.stop()
    print("    PASS Scenario 2")


# ---------------------------------------------------------------------------
# Scenario 3: malformed / corrupted / wrong field count SMS
# ---------------------------------------------------------------------------
def scenario_3(runner):
    print("\n[Scenario 3] Malformed, corrupted and wrong-field-count SMS handling")
    system = runner.new_system("s3")
    bad_messages = [
        ("wrong prefix", "EMERGENCY|SEVERE|CRASH|12.93|77.62|4.2|KA01AB1234|T|ACTIVE|0.9"),
        ("9 fields", "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01AB1234|T|ACTIVE"),
        ("11 fields", "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01AB1234|T|ACTIVE|0.9|EXTRA"),
        ("empty", ""),
        ("non-numeric impact", "THEERAM|SEVERE|CRASH|12.93|77.62|high|KA01AB1234|T|ACTIVE|0.9"),
        ("out-of-range lat", "THEERAM|SEVERE|CRASH|123.0|77.62|4.2|KA01AB1234|T|ACTIVE|0.9"),
        ("missing coordinates", "THEERAM|SEVERE|CRASH||77.62|4.2|KA01AB1234|T|ACTIVE|0.9"),
        ("non-numeric confidence", "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01AB1234|T|ACTIVE|nan?"),
        ("corrupted char", "THEERAM|SEVERE|CRASH|12.93|77.62|4.2|KA01\x07AB|T|ACTIVE|0.9"),
    ]
    for label, raw in bad_messages:
        res = system.process_sms(raw)
        assert res["accepted"] is False and res["status"] == "REJECTED", (label, res)
        step(f"Rejected ({label}): {res['reason']}")

    rejected = system.list_rejected()
    assert len(rejected) == len(bad_messages), len(rejected)
    assert all(r["received_at"] for r in rejected), "rejected messages need timestamps"
    rejected_events = [e for e in system.list_events(limit=200) if e["event_type"] == "REJECTED_SMS"]
    assert len(rejected_events) == len(bad_messages), len(rejected_events)
    step(f"All {len(rejected)} rejected messages stored with timestamps and REJECTED_SMS events")

    ok = system.process_sms(make_sms(regd="KA03EF9012"))
    assert ok["accepted"] and ok["status"] == "NEW_INCIDENT"
    step(f"Server still healthy: valid SMS created incident {ok['incident_id']}")
    print("    PASS Scenario 3")


# ---------------------------------------------------------------------------
# Scenario 4: duplicate / false alert
# ---------------------------------------------------------------------------
def scenario_4(runner):
    print("\n[Scenario 4] Duplicate and altered repeat SMS merged; false alert needs verification")
    system = runner.new_system("s4")
    sms = make_sms(regd="KA04GH3456")
    first = system.process_sms(sms)
    iid = first["incident_id"]
    dup = system.process_sms(sms)
    assert dup["status"] == "DUPLICATE" and dup["incident_id"] == iid and dup["duplicate"]
    step(f"Exact duplicate -> {dup['status']} on same incident {iid}")

    altered = make_sms(regd="KA04GH3456", impact=9.9)
    alt = system.process_sms(altered)
    assert alt["status"] == "ALTERED_REPEAT" and alt["incident_id"] == iid
    step(f"Altered repeat -> {alt['status']} linked to same incident {iid}")

    with dbmod.read_conn(system.db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        inc = conn.execute("SELECT incoming_count FROM incidents WHERE incident_id = ?", (iid,)).fetchone()
    assert total == 1, f"expected 1 incident, got {total}"
    assert inc["incoming_count"] == 3
    step(f"Incident count = {total}; incoming_count = {inc['incoming_count']}")

    cancel = system.process_sms(make_sms(regd="KA04ZZ0001", status="CANCEL", ts="2026-12-20T10:16:00"))
    assert cancel["accepted"] and cancel["priority"] == "VERIFICATION REQUIRED"
    step(f"CANCEL status -> priority {cancel['priority']} (false-alert check)")
    print("    PASS Scenario 4")


# ---------------------------------------------------------------------------
# Scenario 5: dynamic radius expansion
# ---------------------------------------------------------------------------
def scenario_5(runner):
    print("\n[Scenario 5] Dynamic radius expansion when no ambulance is available in initial radius")
    system = runner.new_system("s5")
    lat, lon = 12.9352, 77.6245
    with dbmod.read_conn(system.db_path) as conn:
        ambs = conn.execute("SELECT id, name, lat, lon FROM ems WHERE kind = 'ambulance'").fetchall()
    import location_engine
    inside = 0
    for a in ambs:
        if location_engine.haversine_km(lat, lon, a["lat"], a["lon"]) <= config.INITIAL_RADIUS_KM:
            system.set_ambulance_status(a["id"], "BUSY")
            inside += 1
    step(f"Marked {inside} ambulances inside {config.INITIAL_RADIUS_KM:g} km as BUSY")
    result = system.process_sms(make_sms(regd="KA05JK7890", lat=lat, lon=lon))
    assert result["accepted"] and result["status"] == "NEW_INCIDENT"
    amb = result["ambulance"]
    assert amb["selected"] is not None, "radius expansion should find an available unit"
    assert amb["radius_expanded"] is True, "expected radius expansion"
    assert amb["radius_used_km"] > config.INITIAL_RADIUS_KM
    sel = amb["selected"]
    assert sel["straight_km"] > config.INITIAL_RADIUS_KM
    step(f"Radius expanded to {amb['radius_used_km']:g} km; selected {sel['name']} "
         f"({sel['straight_km']} km straight, ETA {sel['eta_min']} min)")
    print("    PASS Scenario 5")


# ---------------------------------------------------------------------------
# Scenario 6: dead zone -> pending queue -> recovery retry
# ---------------------------------------------------------------------------
def scenario_6(runner):
    print("\n[Scenario 6] Dead-zone failure -> pending queue -> recovery retry without duplicates")
    gateway = SMSGateway(test_mode=True)
    system = runner.new_system("s6", gateway=gateway)
    gateway.set_online(False)
    sms = make_sms(regd="KA06LM2345")
    result = system.process_sms(sms)
    iid = result["incident_id"]
    assert result["notification"]["ok"] is False
    assert result["notification"]["status"] == "PENDING"
    step(f"Link offline. Incident {iid} created; SMS queued as PENDING id {result['notification']['pending_id']}")

    dup = system.process_sms(sms)
    assert dup["status"] == "DUPLICATE"
    pending = [p for p in system.list_pending() if p["incident_id"] == iid]
    assert len(pending) == 1 and pending[0]["status"] == "PENDING"
    step(f"Duplicate SMS merged; pending queue still has {len(pending)} row")

    # A failed retry while still offline increments retries but stays PENDING.
    r1 = system.retry_pending()
    assert r1["failed"] >= 1 and r1["sent"] == 0
    step(f"Retry while offline: {r1}")

    gateway.set_online(True)
    r2 = system.retry_pending()
    assert r2["sent"] >= 1, r2
    pending = [p for p in system.list_pending() if p["incident_id"] == iid]
    assert pending[0]["status"] == "SENT"
    step(f"Link restored. Retry delivered queued SMS: {r2}")

    r3 = system.retry_pending()
    assert r3["attempted"] == 0
    with dbmod.read_conn(system.db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
    assert total == 1, "recovery must not create duplicate incidents"
    step(f"No further retries needed ({r3}); incidents total = {total}")
    show_events(system, iid)
    print("    PASS Scenario 6")


# ---------------------------------------------------------------------------
# Scenario 7: multi-victim single incident
# ---------------------------------------------------------------------------
def scenario_7(runner):
    print("\n[Scenario 7] Multi-victim crash under one incident ID")
    system = runner.new_system("s7")
    sms1 = make_sms(regd="KA07NP6789", ts="2026-12-20T10:20:00", severity="SEVERE", impact=4.0)
    sms2 = make_sms(regd="KA07NP6789", ts="2026-12-20T10:20:08", severity="MODERATE", impact=2.1)
    r1 = system.process_sms(sms1)
    r2 = system.process_sms(sms2)
    assert r1["status"] == "NEW_INCIDENT" and r2["status"] == "MULTI_VICTIM_ADDED"
    assert r2["incident_id"] == r1["incident_id"]
    detail = system.get_incident_detail(r1["incident_id"])
    assert len(detail["victims"]) == 2, detail["victims"]
    step(f"Incident {r1['incident_id']} has {len(detail['victims'])} victims:")
    for v in detail["victims"]:
        step(f"  victim #{v['id']}: status={v['status']} severity={v['severity']} notes={v['notes'][:60]}")
    print("    PASS Scenario 7")


# ---------------------------------------------------------------------------
# Scenario 8: busy closer vs available farther vs unknown availability
# ---------------------------------------------------------------------------
def scenario_8(runner):
    print("\n[Scenario 8] Busy closer ambulance vs available farther vs unknown availability")
    system = runner.new_system("s8")
    lat, lon = 12.9500, 77.6300
    import ambulance_engine
    import location_engine
    with dbmod.read_conn(system.db_path) as conn:
        ambs = conn.execute(
            "SELECT e.id, e.name, e.lat, e.lon, s.status FROM ems e "
            "JOIN ambulance_status s ON s.ems_id = e.id WHERE e.kind = 'ambulance'"
        ).fetchall()
    ranked = sorted(ambs, key=lambda a: location_engine.haversine_km(lat, lon, a["lat"], a["lon"]))
    busy_a, unknown_c, available_b = ranked[0], ranked[1], ranked[2]
    for a in ambs:
        system.set_ambulance_status(a["id"], "BUSY")
    system.set_ambulance_status(available_b["id"], "AVAILABLE")
    with dbmod.write_conn(system.db_path) as conn:
        conn.execute("DELETE FROM ambulance_status WHERE ems_id = ?", (unknown_c["id"],))
    step(f"A (closer, BUSY): {busy_a['name']} at "
         f"{location_engine.haversine_km(lat, lon, busy_a['lat'], busy_a['lon']):.2f} km")
    step(f"C (middle, UNKNOWN availability): {unknown_c['name']} at "
         f"{location_engine.haversine_km(lat, lon, unknown_c['lat'], unknown_c['lon']):.2f} km")
    step(f"B (farther, AVAILABLE): {available_b['name']} at "
         f"{location_engine.haversine_km(lat, lon, available_b['lat'], available_b['lon']):.2f} km")

    with dbmod.read_conn(system.db_path) as conn:
        res = ambulance_engine.select_ambulance(conn, lat, lon, priority="HIGH")
    selected = res["selected"]
    assert selected is not None and selected["id"] == available_b["id"], selected
    step(f"Selected B: {selected['name']} ({selected['availability_status']}, "
         f"{selected['straight_km']} km, ETA {selected['eta_min']} min)")
    print("    PASS Scenario 8")


# ---------------------------------------------------------------------------
# Scenario 9: closer low-trauma vs farther high-trauma hospital
# ---------------------------------------------------------------------------
def scenario_9(runner):
    print("\n[Scenario 9] Closer low-trauma hospital vs farther high-trauma hospital + backup")
    system = runner.new_system("s9")
    lat, lon = 12.8800, 77.7000
    import hospital_engine
    import location_engine
    with dbmod.write_conn(system.db_path) as conn:
        conn.execute("UPDATE hospital_status SET status = 'CLOSED'")
        # ~3 km north (lower capability level 3)
        conn.execute(
            "INSERT INTO ems (name, kind, lat, lon, phone, trauma_level) "
            "VALUES ('Demo Low Trauma Clinic', 'hospital', ?, ?, '+910000003001', 3)",
            (lat + 0.027, lon),
        )
        low_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO hospital_status (ems_id, status, verified, last_updated) "
            "VALUES (?, 'AVAILABLE', 1, ?)", (low_id, dbmod.utc_now()),
        )
        # ~5 km north (high capability level 1)
        conn.execute(
            "INSERT INTO ems (name, kind, lat, lon, phone, trauma_level) "
            "VALUES ('Demo High Trauma Center', 'hospital', ?, ?, '+910000003002', 1)",
            (lat + 0.045, lon),
        )
        high_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO hospital_status (ems_id, status, verified, last_updated) "
            "VALUES (?, 'AVAILABLE', 1, ?)", (high_id, dbmod.utc_now()),
        )
    with dbmod.read_conn(system.db_path) as conn:
        res = hospital_engine.select_hospital(conn, lat, lon, priority="CRITICAL")
    primary, backup = res["primary"], res["backup"]
    assert primary and primary["id"] == high_id, primary
    assert backup and backup["id"] == low_id, backup
    step(f"Primary: {primary['name']} (trauma level {primary['trauma_level']}, "
         f"{primary['straight_km']} km, ETA {primary['eta_min']} min)")
    step(f"Backup:  {backup['name']} (trauma level {backup['trauma_level']}, "
         f"{backup['straight_km']} km, ETA {backup['eta_min']} min)")
    print("    PASS Scenario 9")


SCENARIOS = {
    1: ("Happy path dispatch, ACK and full state progression", scenario_1),
    2: ("Failed ACK timeout escalation (Contact 2 + hospital + backup ambulance)", scenario_2),
    3: ("Malformed / corrupted / wrong-field-count SMS handling", scenario_3),
    4: ("Duplicate / altered repeat / false-alert handling", scenario_4),
    5: ("Dynamic radius expansion when initial radius is fully busy", scenario_5),
    6: ("Dead-zone failure -> pending queue -> recovery retry", scenario_6),
    7: ("Multi-victim crash under one incident ID", scenario_7),
    8: ("Busy closer vs available farther vs unknown availability", scenario_8),
    9: ("Closer low-trauma vs farther high-trauma hospital + backup", scenario_9),
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="THEERAM end-to-end simulation.")
    parser.add_argument("--scenario", type=int, choices=sorted(SCENARIOS), help="Run one scenario")
    parser.add_argument("--list", action="store_true", help="List scenarios")
    parser.add_argument("--timeout", type=float, default=0.6,
                        help="Escalation timeout override in seconds for the demo (config default is 120)")
    parser.add_argument("--db", default=None,
                        help="Use a persistent database file instead of a temp database")
    args = parser.parse_args(argv)

    if args.list:
        for num, (desc, _) in SCENARIOS.items():
            print(f"{num}. {desc}")
        return 0

    selected = [args.scenario] if args.scenario else sorted(SCENARIOS)
    runner = Runner(timeout=args.timeout, db_path=args.db)
    print("=" * 78)
    print("THEERAM simulation (TEST_MODE=True, all SMS redirected to "
          f"{config.TEST_PHONE_NUMBER})")
    print(f"Escalation timeout override: {args.timeout}s "
          f"(config default: {config.ESCALATION_TIMEOUT_SEC}s)")
    print("=" * 78)
    try:
        for num in selected:
            desc, func = SCENARIOS[num]
            print(f"\n### {num}. {desc}")
            func(runner)
    finally:
        runner.cleanup()
    print("\n" + "=" * 78)
    print(f"All {len(selected)} scenario(s) passed.")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
