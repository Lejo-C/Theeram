# Product Requirements Document (PRD)

## Project: THEERAM — AI/ML & Intelligent Emergency Response Server

**Module Owner:** Lejo (AI/ML, Backend, Coordination Engine & Dashboard)  
**Target Environment:** Local-first / Offline-capable (No internet, cloud DB, or external API required for core dispatch)  
**Hardware Interface:** SIMCom A7670C 4G Module via UART (115200 baud)

---

## 1. Project Overview & Objective

**What THEERAM Is About:**  
THEERAM (*The Courage to Call for Help*) goes beyond conventional motorcycle accident detection and blind SMS alerts. It is an **intelligent, offline-first emergency response coordination system** that receives crash alerts over plain 4G SMS, evaluates severity and location reliability, selects the most suitable *available* ambulance and trauma hospital, monitors acknowledgements, and automatically escalates if responders do not reply.

**Core Questions the System Must Answer:**
1. Where did the accident happen, and how reliable is the GPS location?
2. How severe is the emergency?
3. Which ambulance is actually *available and suitable* (not merely the closest)?
4. Which trauma hospital is best equipped to handle the severity?
5. What happens if nobody acknowledges the notification?
6. What happens if cellular connectivity temporarily drops?
7. How is ongoing response progress tracked (`ENROUTE` $\rightarrow$ `ARRIVED`)?
8. How are multiple simultaneous incidents and multi-victim crashes managed?

**Strict Development Boundary (Do Not Modify):**
* ESP32 firmware, MPU6050, GPS integration, and LiPo failover.
* ECE team's 4-gate crash verification algorithm, VAI LED/buzzer, and cancel button.
* Outgoing 10-field SMS generation format from the motorcycle unit.

---

## 2. Core Data Contract (Input Format)

The server receives a plain SMS over UART (115200 baud) with **exactly 10 pipe-delimited (`|`) fields**:

```text
THEERAM|SEVERITY|TYPE|LAT|LON|IMPACT|REGD|TIMESTAMP|STATUS|CONFIDENCE
```

* **Validation Rules:**
  * Must start with `THEERAM`.
  * Must contain exactly 10 fields when split by `|`.
  * `LAT`, `LON`, `IMPACT`, and `CONFIDENCE` must be valid numeric values within realistic bounds (e.g., latitude $-90$ to $90$, longitude $-180$ to $180$).
  * Malformed, truncated, or corrupted messages **must never crash the server**; they are logged to a rejected-messages table.

---

## 3. System Architecture & Deliverables

| File / Module | Responsibility |
| :--- | :--- |
| `config.py` | Central settings: `TEST_MODE`, test phone number, serial port/baud rate, timeouts, retry limits, search radii. |
| `db_init.py` / `hospitals.db` | Local SQLite database initialization and seeding (15+ verified Bengaluru EMS stations & trauma hospitals). |
| `location_engine.py` | Haversine distance formula, coordinate validation, and location confidence estimation. |
| `priority_engine.py` | Lightweight rule-based/ML priority classifier (`CRITICAL`, `HIGH`, `MEDIUM`, `VERIFICATION REQUIRED`). |
| `ambulance_engine.py` | Intelligent ambulance selection, availability tracking, and dynamic radius expansion. |
| `hospital_engine.py` | Hospital suitability matching (primary + alternative recommendation). |
| `incident_manager.py` | Incident lifecycle state machine, duplicate/false-alert detection, and multi-victim tracking. |
| `escalation_engine.py` | Acknowledgement timers, configurable escalation (Contact 1 $\rightarrow$ Contact 2 + Hospital + Backup EMS), and dead-zone retry queue. |
| `server.py` | Main orchestrator: UART SMS listener, parser, REST API (FastAPI) for the local dashboard. |
| `analytics.py` | Contact reliability scoring, historical response time metrics, and rural emergency coverage gap reports. |
| `simulate.py` | CLI demo script simulating valid ACKs, timeout escalations, duplicates, and malformed SMS. |
| `dashboard/` | Lightweight, offline-ready local web UI (React + Vite + Tailwind or static local HTML/JS). |

---

## 4. Database Schema (`hospitals.db`)

### 4.1 `ems` (Required Core Table)
```sql
CREATE TABLE ems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT CHECK(kind IN ('ambulance', 'hospital')) NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    phone TEXT NOT NULL,
    trauma_level INTEGER DEFAULT 0 -- 1 to 3 for hospitals, 0 for ambulances
);
```
*Seed Requirement:* Minimum **15 verified Bengaluru-based** EMS stations and trauma hospitals with realistic coordinates and contact numbers.

### 4.2 Supporting Local Tables
* `ambulance_status (ems_id, status, active_incident_id, last_updated)` — `status` in `AVAILABLE`, `BUSY`, `ENROUTE`, `ARRIVED`.
* `incidents (incident_id, regd, lat, lon, location_confidence, severity, crash_type, impact, sensor_confidence, priority, state, assigned_ambulance_id, primary_hospital_id, backup_hospital_id, created_at, updated_at)`
* `victims (id, incident_id, status, severity, notes)` — supports multi-victim accidents.
* `event_logs (id, incident_id, event_type, message, direction, status, timestamp)` — logs incoming SMS, outgoing alerts, ACKs, escalations, and rejected/malformed messages.
* `pending_queue (id, incident_id, recipient_phone, payload, retries, status, last_attempt_at)` — dead-zone SMS recovery queue.
* `contact_stats (phone, total_sent, total_acked, avg_ack_seconds, reliability_score)` — contact reliability scoring.

---

## 5. Step-by-Step Implementation Roadmap

### Phase 1: Foundation & Core SMS-to-Dispatch Spine (Priority 1)
*Goal: Process a raw 10-field SMS end-to-end and store it locally with zero external dependencies.*

- [ ] **Step 1.1: Create `config.py`**
  * Define `TEST_MODE = True` (redirects **all** outgoing SMS to a single `TEST_PHONE_NUMBER` so real emergency services are never notified).
  * Set `SERIAL_PORT`, `BAUD_RATE = 115200`, `ESCALATION_TIMEOUT_SEC = 120`, `INITIAL_RADIUS_KM = 5.0`, `MAX_RADIUS_KM = 25.0`, `RADIUS_STEP_KM = 5.0`, `SMS_RETRY_COUNT = 3`.
- [ ] **Step 1.2: Build `db_init.py` and seed `hospitals.db`**
  * Create all tables listed in Section 4.
  * Seed at least 15 real Bengaluru hospitals and ambulance stations (e.g., NIMHANS, Victoria Hospital, St. John's, Manipal, Apollo, Bowring, KIMS, plus local EMS hubs) with realistic `lat`/`lon` and `trauma_level`.
- [ ] **Step 1.3: Build `location_engine.py`**
  * Implement Haversine great-circle distance calculation:
    $$d = 2R \arcsin\left(\sqrt{\sin^2\left(\frac{\Delta\phi}{2}\right) + \cos(\phi_1)\cos(\phi_2)\sin^2\left(\frac{\Delta\lambda}{2}\right)}\right)$$
    where $R = 6371\text{ km}$.
  * Add coordinate sanity checks (flagging `(0,0)`, missing, or suspicious values) and return a `location_confidence` status (`HIGH`, `MEDIUM`, `LOW_SUSPICIOUS`, `FALLBACK_LAST_VALID`).
- [ ] **Step 1.4: Build the SMS Parser in `server.py`**
  * Implement strict 10-field pipe-delimited parsing returning a Python dictionary.
  * Wrap UART (`pyserial` at 115200 baud) inside an isolated adapter function so the system can run without physical hardware during testing.
  * Route any invalid messages to `event_logs` (`event_type = 'REJECTED_SMS'`).

### Phase 2: Intelligent Coordination Engines (Priority 2)
*Goal: Move from simple nearest-neighbor alerts to smart, context-aware emergency coordination.*

- [ ] **Step 2.1: `priority_engine.py`**
  * Implement a fast, deterministic decision-support model using `impact`, `severity`, `status`, and `sensor_confidence`.
  * Output: `CRITICAL`, `HIGH`, `MEDIUM`, or `VERIFICATION REQUIRED`.
  * *Constraint:* Must never block or delay emergency notification.
- [ ] **Step 2.2: `ambulance_engine.py`**
  * Filter out `BUSY` / `ENROUTE` / `ARRIVED` ambulances.
  * Score `AVAILABLE` candidates using distance, estimated response time (road multiplier $\approx 1.35 \times$ Haversine distance if traffic data is unavailable), severity match, and ACK history.
  * Implement **Dynamic Radius Expansion**: if no suitable ambulance is found within `INITIAL_RADIUS_KM`, expand by `RADIUS_STEP_KM` up to `MAX_RADIUS_KM`.
- [ ] **Step 2.3: `hospital_engine.py`**
  * Rank hospitals using `trauma_level`, crash severity, availability, and distance.
  * Return **both** a primary recommended hospital and an alternative backup hospital.
- [ ] **Step 2.4: `incident_manager.py`**
  * Implement **False-Alert & Duplicate Detection**: check if an active incident exists with matching `regd` or within a short time window and small distance radius; update the existing record rather than duplicating.
  * Implement the **Emergency Response Continuity State Machine**:  
    `ALERT_RECEIVED` $\rightarrow$ `EMS_NOTIFIED` $\rightarrow$ `EMS_ACKNOWLEDGED` $\rightarrow$ `ENROUTE` $\rightarrow$ `ARRIVED` $\rightarrow$ `INCIDENT_CLOSED`.
  * Support adding multiple victim records under one `incident_id`.

### Phase 3: Escalation, Dead-Zone Recovery & Analytics (Priority 3)
*Goal: Guarantee reliability when contacts ignore alerts or connectivity drops.*

- [ ] **Step 3.1: `escalation_engine.py`**
  * On incident creation, notify Contact 1 (redirected to `TEST_PHONE_NUMBER` when `TEST_MODE = True`) and start a configurable 2-minute timer.
  * If no valid ACK arrives before timeout: escalate to Contact 2, notify the selected hospital, and offer/notify the next best available ambulance.
  * Monitor state progression thresholds (e.g., an ACK without `ENROUTE` update triggers a follow-up escalation).
  * Log every notification, ACK, and escalation with timestamps; prevent duplicate alert spam.
- [ ] **Step 3.2: Dead-Zone Recovery Queue**
  * Store all outgoing SMS payloads in `pending_queue`.
  * If serial/modem send fails, retain as `PENDING` and retry automatically when connectivity returns (up to `SMS_RETRY_COUNT`).
- [ ] **Step 3.3: `analytics.py`**
  * Update `contact_stats` on each notification/ACK to compute ACK rate and average ACK time.
  * Provide a local **Rural Emergency Coverage Intelligence** function that analyzes `hospitals.db` + incident history to flag areas with distant trauma hospitals or ambulance gaps.

### Phase 4: Simulation & Local Monitoring Dashboard (Priority 4)
*Goal: Deliver a rock-solid, impressive live demo for hackathon judges.*

- [ ] **Step 4.1: Build `simulate.py`**
  * Include CLI flags/menus to run:
    1. **Successful Dispatch Scenario:** Valid 10-field SMS $\rightarrow$ parsed $\rightarrow$ priority & location check $\rightarrow$ ambulance + hospital selected $\rightarrow$ ACK received $\rightarrow$ `ENROUTE` $\rightarrow$ `ARRIVED`.
    2. **Escalation Scenario:** Valid 10-field SMS $\rightarrow$ dispatched $\rightarrow$ **No ACK (simulated timeout)** $\rightarrow$ automatic escalation to Contact 2 & backup ambulance.
    3. **Edge-Case Stress Test:** Malformed SMS (rejected safely) + duplicate SMS (merged into existing incident).
- [ ] **Step 4.2: Build `dashboard/` (Local Web Interface)**
  * Connect to FastAPI endpoints served locally by `server.py` (no external CDNs or internet-dependent map tiles required).
  * Display:
    * Incoming alerts feed, incident ID, crash location & confidence badge, severity, rider status.
    * Assigned ambulance, live status (`AVAILABLE`/`BUSY`/`ENROUTE`/`ARRIVED`), and alternative options.
    * Primary & backup trauma hospitals with estimated response times.
    * Notification/ACK status, escalation timeline, and incident progress stepper.
    * Demo controls (buttons to inject mock SMS, trigger ACK, or simulate responder status updates).

---

## 6. Acceptance Criteria & Definition of Done

1. **Zero-Internet Operation:** Unplugging internet/Wi-Fi does not break SMS parsing, SQLite lookups, Haversine ranking, escalation timers, or the local dashboard.
2. **Safety Gate:** With `TEST_MODE = True`, **0** real hospitals or emergency numbers ever receive an SMS.
3. **Crash Resilience:** Malformed SMS messages with missing fields, bad coordinates, or extra delimiters are rejected cleanly and recorded in `event_logs`.
4. **End-to-End Traceability:** Every incident displays a timestamped audit trail from `ALERT_RECEIVED` through dispatch, ACK/escalation, and `ARRIVED`.
5. **Demo Readiness:** Both the **Happy Path** (ACK received) and **Timeout Escalation Path** (no ACK) can be demonstrated live in under 3 minutes via `simulate.py` and the local dashboard.