"""Create and seed the local SQLite database (hospitals.db).

Usage:
    python db_init.py            # create tables and seed when ems is empty
    python db_init.py --reset    # drop all data and seed again
"""

import argparse
import sys
from pathlib import Path

import config
from db import get_connection, resolve_db_path, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS ems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT CHECK(kind IN ('ambulance', 'hospital')) NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    phone TEXT NOT NULL,
    trauma_level INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ambulance_status (
    ems_id INTEGER PRIMARY KEY REFERENCES ems(id) ON DELETE CASCADE,
    status TEXT CHECK(status IN ('AVAILABLE', 'BUSY', 'ENROUTE', 'ARRIVED')) NOT NULL,
    active_incident_id TEXT,
    last_updated TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hospital_status (
    ems_id INTEGER PRIMARY KEY REFERENCES ems(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'AVAILABLE',
    verified INTEGER NOT NULL DEFAULT 1,
    last_updated TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    regd TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    location_confidence TEXT NOT NULL,
    severity TEXT NOT NULL,
    crash_type TEXT NOT NULL,
    impact REAL NOT NULL,
    sensor_confidence REAL NOT NULL,
    priority TEXT NOT NULL,
    state TEXT NOT NULL,
    assigned_ambulance_id INTEGER,
    primary_hospital_id INTEGER,
    backup_hospital_id INTEGER,
    backup_ambulance_id INTEGER,
    escalation_level INTEGER NOT NULL DEFAULT 0,
    incoming_count INTEGER NOT NULL DEFAULT 1,
    sms_timestamp TEXT,
    ambulance_straight_km REAL,
    ambulance_eta_min REAL,
    hospital_straight_km REAL,
    hospital_eta_min REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS victims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    severity TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS event_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'SYSTEM',
    status TEXT NOT NULL DEFAULT 'INFO',
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rejected_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_message TEXT NOT NULL,
    reason TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT,
    recipient_phone TEXT NOT NULL,
    actual_phone TEXT,
    payload TEXT NOT NULL,
    retries INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    last_attempt_at TEXT,
    notification_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contact_stats (
    phone TEXT PRIMARY KEY,
    total_sent INTEGER NOT NULL DEFAULT 0,
    total_acked INTEGER NOT NULL DEFAULT 0,
    avg_ack_seconds REAL NOT NULL DEFAULT 0,
    reliability_score REAL NOT NULL DEFAULT 0,
    total_missed INTEGER NOT NULL DEFAULT 0,
    total_delivery_failed INTEGER NOT NULL DEFAULT 0,
    last_ack_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    recipient_role TEXT NOT NULL,
    recipient_phone TEXT NOT NULL,
    actual_phone TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'SENT',
    escalation_level INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL,
    acked_at TEXT,
    ack_seconds REAL
);

CREATE TABLE IF NOT EXISTS incoming_sms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_message TEXT NOT NULL,
    sender TEXT,
    fingerprint TEXT NOT NULL,
    incident_id TEXT,
    result TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_incidents_state ON incidents(state);
CREATE INDEX IF NOT EXISTS idx_incidents_regd ON incidents(regd);
CREATE INDEX IF NOT EXISTS idx_events_incident ON event_logs(incident_id);
CREATE INDEX IF NOT EXISTS idx_notifications_incident ON notifications(incident_id);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_queue(status);
CREATE INDEX IF NOT EXISTS idx_incoming_fingerprint ON incoming_sms(fingerprint);
"""

# >= 15 Bengaluru facilities. Phones are mock placeholders (not real lines).
# TEST_MODE redirects every outgoing SMS to config.TEST_PHONE_NUMBER.
SEED_EMS = [
    # --- Trauma hospitals (kind, trauma_level 1=highest) ---
    ("Victoria Hospital (BMCRI)", "hospital", 12.9610, 77.5735, "+910000001001", 1),
    ("St. John's Medical College Hospital", "hospital", 12.9330, 77.6220, "+910000001002", 1),
    ("Manipal Hospital Old Airport Road", "hospital", 12.9590, 77.6490, "+910000001003", 1),
    ("Apollo Hospital Bannerghatta Road", "hospital", 12.8940, 77.5970, "+910000001004", 1),
    ("Narayana Health City", "hospital", 12.8060, 77.6180, "+910000001005", 1),
    ("Aster CMI Hospital Hebbal", "hospital", 13.0430, 77.5910, "+910000001006", 1),
    ("NIMHANS", "hospital", 12.9422, 77.5995, "+910000001007", 2),
    ("Bowring and Lady Curzon Hospital", "hospital", 12.9850, 77.6030, "+910000001008", 2),
    ("KIMS Hospital Vittal Mallya Road", "hospital", 12.9720, 77.5950, "+910000001009", 2),
    ("Fortis Hospital Bannerghatta Road", "hospital", 12.8900, 77.5990, "+910000001010", 2),
    ("Sparsh Hospital Yeshwanthpur", "hospital", 13.0230, 77.5540, "+910000001011", 2),
    ("Rajarajeswari Medical College", "hospital", 12.9200, 77.5000, "+910000001012", 2),
    ("Jayadeva Institute of Cardiology", "hospital", 12.8840, 77.5980, "+910000001013", 2),
    ("KC General Hospital Malleshwaram", "hospital", 13.0030, 77.5670, "+910000001014", 3),
    ("ESI Hospital Rajajinagar", "hospital", 12.9950, 77.5500, "+910000001015", 3),
    ("Baptist Hospital Hebbal", "hospital", 13.0445, 77.5905, "+910000001016", 3),
    # --- Ambulance / EMS stations ---
    ("Koramangala EMS Station", "ambulance", 12.9352, 77.6245, "+910000002001", 0),
    ("HSR Layout EMS Station", "ambulance", 12.9121, 77.6446, "+910000002002", 0),
    ("Jayanagar EMS Station", "ambulance", 12.9308, 77.5838, "+910000002003", 0),
    ("Shivajinagar EMS Station", "ambulance", 12.9857, 77.6040, "+910000002004", 0),
    ("Indiranagar EMS Station", "ambulance", 12.9784, 77.6408, "+910000002005", 0),
    ("Malleshwaram EMS Station", "ambulance", 13.0030, 77.5709, "+910000002006", 0),
    ("Yeshwanthpur EMS Station", "ambulance", 13.0220, 77.5560, "+910000002007", 0),
    ("Electronic City EMS Station", "ambulance", 12.8452, 77.6602, "+910000002008", 0),
    ("Whitefield EMS Station", "ambulance", 12.9698, 77.7500, "+910000002009", 0),
    ("Hebbal EMS Station", "ambulance", 13.0358, 77.5970, "+910000002010", 0),
    ("Rajajinagar EMS Station", "ambulance", 12.9915, 77.5520, "+910000002011", 0),
    ("Kengeri EMS Station", "ambulance", 12.9080, 77.4850, "+910000002012", 0),
]


DROP_STATEMENTS = [
    "DROP TABLE IF EXISTS notifications",
    "DROP TABLE IF EXISTS incoming_sms",
    "DROP TABLE IF EXISTS pending_queue",
    "DROP TABLE IF EXISTS contact_stats",
    "DROP TABLE IF EXISTS rejected_messages",
    "DROP TABLE IF EXISTS event_logs",
    "DROP TABLE IF EXISTS victims",
    "DROP TABLE IF EXISTS incidents",
    "DROP TABLE IF EXISTS hospital_status",
    "DROP TABLE IF EXISTS ambulance_status",
    "DROP TABLE IF EXISTS ems",
]


def init_db(db_path=None, reset: bool = False) -> Path:
    """Create schema and seed data. Returns the database path."""
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        if reset:
            # Fixed internal list of table names; no user input in DDL.
            for drop_stmt in DROP_STATEMENTS:
                conn.execute(drop_stmt)
        conn.executescript(SCHEMA)
        count = conn.execute("SELECT COUNT(*) FROM ems").fetchone()[0]
        if count == 0:
            now = utc_now()
            for name, kind, lat, lon, phone, trauma in SEED_EMS:
                cur = conn.execute(
                    "INSERT INTO ems (name, kind, lat, lon, phone, trauma_level) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (name, kind, lat, lon, phone, trauma),
                )
                ems_id = cur.lastrowid
                if kind == "ambulance":
                    conn.execute(
                        "INSERT INTO ambulance_status (ems_id, status, active_incident_id, last_updated) "
                        "VALUES (?, 'AVAILABLE', NULL, ?)",
                        (ems_id, now),
                    )
                else:
                    conn.execute(
                        "INSERT INTO hospital_status (ems_id, status, verified, last_updated) "
                        "VALUES (?, 'AVAILABLE', 1, ?)",
                        (ems_id, now),
                    )
        conn.commit()
    finally:
        conn.close()
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Initialise the THEERAM SQLite database.")
    parser.add_argument("--db", default=str(config.DB_PATH), help="Path to the SQLite file")
    parser.add_argument("--reset", action="store_true", help="Drop and reseed all tables")
    args = parser.parse_args(argv)
    path = init_db(args.db, reset=args.reset)
    conn = get_connection(path)
    try:
        rows = conn.execute(
            "SELECT kind, COUNT(*) AS n FROM ems GROUP BY kind ORDER BY kind"
        ).fetchall()
        summary = ", ".join(f"{r['n']} {r['kind']}s" for r in rows)
    finally:
        conn.close()
    print(f"Database ready: {path} ({summary})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
