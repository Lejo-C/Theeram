"""Central configuration for THEERAM.

All values are local. Core processing needs no internet connection.
"""

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "hospitals.db"
DASHBOARD_DIR = BASE_DIR / "dashboard"

# ---------------------------------------------------------------------------
# Safety gate
# ---------------------------------------------------------------------------
# When TEST_MODE is True, every outgoing SMS is redirected to TEST_PHONE_NUMBER.
# Real hospitals, ambulances and emergency numbers never receive a message.
TEST_MODE = True
TEST_PHONE_NUMBER = "+919999900000"   # mock test handset, not a real service
SERVER_SIM_NUMBER = "+919999900001"   # local SIM identity used in logs
CONTACT_2_PHONE = "+910000000900"     # mock regional EMS control desk (contact 2)

# ---------------------------------------------------------------------------
# SIMCom A7670C UART settings
# ---------------------------------------------------------------------------
# Change SERIAL_PORT to the COM port of the SIMCom A7670C module on the field
# laptop (for example "COM4" or "COM7"). Baud rate is fixed at 115200.
SERIAL_PORT = "COM3"
BAUD_RATE = 115200
SERIAL_TIMEOUT_SEC = 1.0
SERIAL_ENABLED = True  # auto-falls back to simulation when the port is absent

# ---------------------------------------------------------------------------
# Escalation and retry settings
# ---------------------------------------------------------------------------
ESCALATION_TIMEOUT_SEC = 120          # 2 minute default ACK window
FOLLOWUP_TIMEOUT_SEC = 120            # ACK without ENROUTE follow-up window
SMS_RETRY_COUNT = 3
RETRY_INTERVAL_SEC = 5
ESCALATION_POLL_SEC = 0.25

# ---------------------------------------------------------------------------
# Search radii and travel estimation
# ---------------------------------------------------------------------------
INITIAL_RADIUS_KM = 5.0
MAX_RADIUS_KM = 25.0
RADIUS_STEP_KM = 5.0

ROAD_MULTIPLIER = 1.35      # straight-line km -> estimated road km
AVG_SPEED_KMH = 30.0        # city ambulance average speed, no live traffic data

# ---------------------------------------------------------------------------
# Duplicate / false-alert detection
# ---------------------------------------------------------------------------
DUPLICATE_DISTANCE_KM = 0.5
DUPLICATE_TIME_WINDOW_SEC = 120

# ---------------------------------------------------------------------------
# Validation bounds
# ---------------------------------------------------------------------------
MIN_CONFIDENCE_VERIFICATION = 0.5
IMPACT_MAX = 100.0

# Bengaluru bounding box used for location sanity checks and coverage grids
BENGALURU_BOUNDS = {
    "lat_min": 12.70,
    "lat_max": 13.25,
    "lon_min": 77.30,
    "lon_max": 78.00,
}

# ---------------------------------------------------------------------------
# Incident state machine (ordered)
# ---------------------------------------------------------------------------
INCIDENT_STATES = [
    "ALERT_RECEIVED",
    "EMS_NOTIFIED",
    "EMS_ACKNOWLEDGED",
    "ENROUTE",
    "ARRIVED",
    "INCIDENT_CLOSED",
]

AMBULANCE_STATUSES = ["AVAILABLE", "BUSY", "ENROUTE", "ARRIVED"]
PRIORITY_LEVELS = ["CRITICAL", "HIGH", "MEDIUM", "VERIFICATION REQUIRED"]
