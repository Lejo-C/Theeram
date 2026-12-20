"""THEERAM local REST server and static dashboard host.

Run:
    python server.py                 # http://127.0.0.1:8000
    python server.py --port 8080
"""

import argparse
from contextlib import asynccontextmanager
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config
from coordinator import TheeramSystem
from sms_parser import parse_sms  # re-exported for tests and callers

# Server-wide coordinator. The scheduler and serial listener start in lifespan.
system = TheeramSystem(start_scheduler=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    system.escalation.start()
    gateway = system.gateway
    if not gateway.test_mode and config.SERIAL_ENABLED:
        def _on_serial_sms(raw, sender):
            system.process_sms(raw, sender)
        gateway.start_serial_listener(_on_serial_sms)
    try:
        yield
    finally:
        system.escalation.stop()
        gateway.stop()


app = FastAPI(title="THEERAM Local Emergency Coordination", lifespan=lifespan)


class SMSIn(BaseModel):
    raw: str
    sender: Optional[str] = "SIM_INJECT"


class ACKIn(BaseModel):
    phone: Optional[str] = None


class AdvanceIn(BaseModel):
    state: Optional[str] = None
    actor: Optional[str] = "EMS"


class VictimIn(BaseModel):
    status: str = "ALERTED"
    severity: str = "UNKNOWN"
    notes: Optional[str] = None


class EMSStatusIn(BaseModel):
    status: str
    incident_id: Optional[str] = None


class LinkIn(BaseModel):
    online: bool


class EscalateIn(BaseModel):
    reason: Optional[str] = "manual escalation"


# ---------------------------------------------------------------------------
# Status and configuration
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "test_mode": config.TEST_MODE, "service": "theeram"}


@app.get("/api/status")
def status():
    return system.status()


# ---------------------------------------------------------------------------
# SMS ingestion
# ---------------------------------------------------------------------------
@app.post("/api/sms/inject")
def inject_sms(payload: SMSIn):
    try:
        result = system.process_sms(payload.raw, sender=payload.sender or "SIM_INJECT")
    except Exception as exc:  # keep the server alive; report the error
        raise HTTPException(status_code=500, detail=f"SMS processing error: {exc}")
    return result


@app.post("/api/sms/parse")
def parse_only(payload: SMSIn):
    """Preview parsing without storing anything."""
    return parse_sms(payload.raw)


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------
@app.get("/api/incidents")
def list_incidents(active_only: bool = False, limit: int = 50):
    return {"incidents": system.list_incidents(active_only=active_only, limit=limit)}


@app.get("/api/incidents/{incident_id}")
def get_incident(incident_id: str):
    detail = system.get_incident_detail(incident_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"incident {incident_id} not found")
    return detail


@app.post("/api/incidents/{incident_id}/ack")
def ack_incident(incident_id: str, payload: Optional[ACKIn] = None):
    phone = payload.phone if payload else None
    result = system.ack_incident(incident_id, phone=phone)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


@app.post("/api/incidents/{incident_id}/advance")
def advance_incident(incident_id: str, payload: Optional[AdvanceIn] = None):
    target = payload.state if payload else None
    actor = payload.actor if payload else "EMS"
    result = system.advance_incident(incident_id, target_state=target, actor=actor or "EMS")
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


@app.post("/api/incidents/{incident_id}/status")
def update_incident_status(incident_id: str, payload: AdvanceIn):
    """Alias of /advance for state updates such as ENROUTE or ARRIVED."""
    result = system.advance_incident(
        incident_id, target_state=payload.state, actor=payload.actor or "EMS"
    )
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


@app.post("/api/incidents/{incident_id}/escalate")
def escalate_incident(incident_id: str, payload: Optional[EscalateIn] = None):
    reason = payload.reason if payload else "manual escalation"
    result = system.escalate_now(incident_id, reason=reason or "manual escalation")
    if result.get("error"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.post("/api/incidents/{incident_id}/followup")
def followup_incident(incident_id: str):
    result = system.followup_now(incident_id)
    if result.get("error"):
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.post("/api/incidents/{incident_id}/victims")
def add_victim(incident_id: str, payload: VictimIn):
    result = system.add_victim(incident_id, payload.status, payload.severity, payload.notes)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error"))
    return result


# ---------------------------------------------------------------------------
# EMS and hospitals
# ---------------------------------------------------------------------------
@app.get("/api/ems")
def list_ems():
    ems = system.list_ems()
    return {
        "ambulances": [e for e in ems if e["kind"] == "ambulance"],
        "hospitals": [e for e in ems if e["kind"] == "hospital"],
    }


@app.post("/api/ems/{ems_id}/status")
def set_ems_status(ems_id: int, payload: EMSStatusIn):
    result = system.set_ambulance_status(ems_id, payload.status.upper(), payload.incident_id)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


# ---------------------------------------------------------------------------
# Logs, queue and analytics
# ---------------------------------------------------------------------------
@app.get("/api/rejected")
def rejected(limit: int = 100):
    return {"rejected": system.list_rejected(limit=limit)}


@app.get("/api/pending")
def pending(limit: int = 100):
    return {"pending": system.list_pending(limit=limit)}


@app.get("/api/events")
def events(incident_id: Optional[str] = None, limit: int = 200):
    return {"events": system.list_events(incident_id=incident_id, limit=limit)}


@app.get("/api/analytics/coverage")
def coverage():
    return system.coverage_report()


@app.get("/api/analytics/metrics")
def metrics():
    return system.response_metrics()


@app.get("/api/analytics/contacts")
def contacts():
    return {"contacts": system.contacts_report()}


# ---------------------------------------------------------------------------
# Demo controls
# ---------------------------------------------------------------------------
@app.post("/api/demo/link")
def set_link(payload: LinkIn):
    return system.set_link_online(payload.online)


@app.post("/api/demo/retry")
def retry_pending():
    return system.retry_pending()


@app.post("/api/demo/reset")
def reset_demo():
    return system.reset()


# ---------------------------------------------------------------------------
# Local dashboard (offline static files)
# ---------------------------------------------------------------------------
if config.DASHBOARD_DIR.exists():
    app.mount("/", StaticFiles(directory=str(config.DASHBOARD_DIR), html=True),
              name="dashboard")


def main():
    parser = argparse.ArgumentParser(description="Run the THEERAM local server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
