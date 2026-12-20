"""Strict parser for the 10-field pipe-delimited THEERAM SMS contract.

Format:
    THEERAM|SEVERITY|TYPE|LAT|LON|IMPACT|REGD|TIMESTAMP|STATUS|CONFIDENCE
"""

import math
import re

import config
import location_engine

REQUIRED_FIELD_COUNT = 10
PREFIX = "THEERAM"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f\ufffd]")


def _valid_text(value: str) -> bool:
    return bool(value) and not _CONTROL_CHARS.search(value)


def parse_sms(raw_message) -> dict:
    """Parse and validate a raw SMS string.

    Always returns a dict, never raises:
        {"ok": True, "data": {...parsed fields...}}
        {"ok": False, "reason": "...", "raw": "..."}
    """
    raw = "" if raw_message is None else str(raw_message)
    stripped = raw.strip()
    if not stripped:
        return {"ok": False, "reason": "empty message", "raw": raw}
    if _CONTROL_CHARS.search(stripped):
        return {"ok": False, "reason": "control or corrupted characters in message", "raw": raw}

    fields = stripped.split("|")
    if len(fields) != REQUIRED_FIELD_COUNT:
        return {
            "ok": False,
            "reason": f"expected {REQUIRED_FIELD_COUNT} fields, got {len(fields)}",
            "raw": raw,
        }

    (prefix, severity, crash_type, lat_s, lon_s, impact_s,
     regd, sms_ts, status, conf_s) = [f.strip() for f in fields]

    if prefix != PREFIX:
        return {"ok": False, "reason": f"invalid prefix '{prefix}' (expected {PREFIX})", "raw": raw}

    if not _valid_text(severity):
        return {"ok": False, "reason": "missing severity", "raw": raw}
    if not _valid_text(crash_type):
        return {"ok": False, "reason": "missing crash type", "raw": raw}
    if not _valid_text(regd):
        return {"ok": False, "reason": "missing vehicle registration", "raw": raw}
    if not _valid_text(sms_ts):
        return {"ok": False, "reason": "missing timestamp", "raw": raw}
    if not _valid_text(status):
        return {"ok": False, "reason": "missing status", "raw": raw}

    if not lat_s or not lon_s:
        return {"ok": False, "reason": "missing coordinates", "raw": raw}
    try:
        lat = float(lat_s)
        lon = float(lon_s)
    except ValueError:
        return {"ok": False, "reason": "coordinates are not numeric", "raw": raw}
    if math.isnan(lat) or math.isnan(lon) or math.isinf(lat) or math.isinf(lon):
        return {"ok": False, "reason": "coordinates are not finite", "raw": raw}
    ok, reason = location_engine.validate_coordinates(lat, lon)
    if not ok:
        return {"ok": False, "reason": reason, "raw": raw}

    try:
        impact = float(impact_s)
    except ValueError:
        return {"ok": False, "reason": "impact is not numeric", "raw": raw}
    if math.isnan(impact) or math.isinf(impact) or impact < 0 or impact > config.IMPACT_MAX:
        return {"ok": False, "reason": f"impact {impact_s} out of range 0..{config.IMPACT_MAX:g}", "raw": raw}

    try:
        conf = float(conf_s)
    except ValueError:
        return {"ok": False, "reason": "confidence is not numeric", "raw": raw}
    if math.isnan(conf) or math.isinf(conf) or conf < 0 or conf > 100:
        return {"ok": False, "reason": f"confidence {conf_s} out of range 0..100", "raw": raw}
    # Accept either 0..1 fraction or 0..100 percentage and normalize to 0..1.
    conf_norm = conf / 100.0 if conf > 1.0 else conf

    return {
        "ok": True,
        "data": {
            "prefix": prefix,
            "severity": severity.upper(),
            "crash_type": crash_type.upper(),
            "lat": lat,
            "lon": lon,
            "impact": impact,
            "regd": regd.upper(),
            "sms_timestamp": sms_ts,
            "status": status.upper(),
            "sensor_confidence": round(conf_norm, 4),
            "raw": stripped,
        },
    }
