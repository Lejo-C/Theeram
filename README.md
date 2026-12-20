# THEERAM

THEERAM is a local emergency response coordination system. It takes crash alerts sent as SMS, checks the location, decides how urgent the incident is, and helps find an ambulance and a suitable hospital. A web dashboard lets a coordinator follow incidents and response updates.

The project runs on a local computer and stores its data in SQLite. It can be used in simulation mode without a modem. It can also connect to a SIMCom A7670C modem for SMS over a serial port.

## How it works

1. THEERAM receives a crash message with 10 fields.
2. It checks the message and location, then assigns a priority using simple rules.
3. It looks for an available ambulance and nearby trauma hospitals in its local database.
4. It tracks acknowledgements and incident progress, and can retry or escalate when there is no response.
5. The dashboard shows incidents and system activity in your browser.

The priority rules and travel time are estimates. Travel time uses a simple road-distance factor and average speed; it does not use live traffic.

Expected message format:

```text
THEERAM|SEVERITY|TYPE|LAT|LON|IMPACT|REGD|TIMESTAMP|STATUS|CONFIDENCE
```

Example:

```text
THEERAM|SEVERE|MOTORCYCLE_CRASH|12.9352|77.6245|4.2|KA01AB1234|2026-12-20T10:15:00Z|ACTIVE|0.92
```

## Setup on Windows

Install Python 3.10 or newer, then open PowerShell in the project folder and run:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python db_init.py
python server.py
```

Open <http://127.0.0.1:8000/> in your browser to use the dashboard. Keep the PowerShell window open while the server is running.

To run the built-in simulations, open another PowerShell window, activate `.venv`, and run:

```powershell
python simulate.py
```

## Safety and modem setup

`config.py` has `TEST_MODE = True` by default. Outgoing messages are redirected to a mock test number in this mode. Keep test mode on for local use. Before any real messaging, configure the serial port and verified contact numbers in `config.py`, and only then turn test mode off. The project also needs a compatible SIMCom A7670C modem for hardware SMS.

## Main files

- `server.py` runs the local API and serves the dashboard.
- `coordinator.py` connects the message, incident, ambulance, hospital, and escalation parts.
- `sms_parser.py` reads and checks incoming crash messages.
- `hospitals.db` stores the local hospital and ambulance data.
- `dashboard/` contains the browser interface.
- `simulate.py` runs example emergency scenarios.
- `tests/` contains automated tests.
- `config.py` contains local settings, including test mode and modem options.

The repository contains coordination software only. It does not include vehicle crash detection hardware or firmware.
