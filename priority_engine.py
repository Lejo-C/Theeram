"""Fast, deterministic, rule-based emergency priority classifier.

This is a transparent decision-support baseline (no trained ML model), because
no historical labeled crash dataset exists locally. It runs in-process with no
I/O and must never delay initial notification or dispatch.
"""

import config

SEVERITY_POINTS = {
    "CRITICAL": 50,
    "SEVERE": 50,
    "HIGH": 35,
    "MODERATE": 20,
    "MEDIUM": 20,
    "MINOR": 5,
    "LOW": 5,
}

VERIFICATION_STATUSES = {"CANCEL", "CANCELLED", "CANCELED", "FALSE", "SUSPECT"}


def classify_priority(severity, impact, status="ACTIVE", sensor_confidence=1.0) -> dict:
    """Classify an alert into CRITICAL, HIGH, MEDIUM or VERIFICATION REQUIRED.

    Inputs are taken directly from the 10-field SMS. Returns:
        priority, score, reasons (list of short strings)
    """
    reasons = []
    sev = str(severity or "").strip().upper()
    status_u = str(status or "").strip().upper()
    try:
        impact_f = float(impact)
    except (TypeError, ValueError):
        impact_f = 0.0
    try:
        conf = float(sensor_confidence)
    except (TypeError, ValueError):
        conf = 0.0
    if conf > 1.0:
        conf = conf / 100.0
    conf = max(0.0, min(1.0, conf))

    # Verification overrides: low sensor confidence or explicit cancel/false flag.
    if status_u in VERIFICATION_STATUSES:
        return {
            "priority": "VERIFICATION REQUIRED",
            "score": 0,
            "reasons": [f"status '{status_u}' indicates a possible false alert or cancellation"],
        }
    if conf < config.MIN_CONFIDENCE_VERIFICATION:
        return {
            "priority": "VERIFICATION REQUIRED",
            "score": 0,
            "reasons": [f"sensor confidence {conf:.2f} below {config.MIN_CONFIDENCE_VERIFICATION}"],
        }

    score = 0
    sev_points = SEVERITY_POINTS.get(sev, 10)
    score += sev_points
    reasons.append(f"severity {sev or 'UNKNOWN'} (+{sev_points})")

    if impact_f >= 5.0:
        pts = 30
    elif impact_f >= 3.0:
        pts = 20
    elif impact_f >= 1.5:
        pts = 10
    else:
        pts = 0
    score += pts
    reasons.append(f"impact {impact_f:g}g (+{pts})")

    if status_u in ("CONFIRMED", "ACTIVE", "AUTO_CONFIRMED", "CRASH"):
        score += 10
        reasons.append(f"status {status_u} (+10)")

    if conf >= 0.8:
        score += 10
        reasons.append(f"sensor confidence {conf:.2f} (+10)")
    elif conf >= 0.6:
        score += 5
        reasons.append(f"sensor confidence {conf:.2f} (+5)")

    if score >= 70:
        priority = "CRITICAL"
    elif score >= 45:
        priority = "HIGH"
    else:
        priority = "MEDIUM"

    return {"priority": priority, "score": score, "reasons": reasons}
