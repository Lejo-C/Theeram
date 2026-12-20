"""Small SQLite helper layer with parameterized access and thread safety."""

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import config

# One process-wide lock serializes writes. WAL mode lets readers continue.
_write_lock = threading.RLock()


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def parse_iso(ts: str):
    """Parse an ISO timestamp produced by utc_now(). Returns None on failure."""
    if not ts:
        return None
    try:
        text = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def resolve_db_path(db_path=None) -> Path:
    if db_path is None:
        return Path(config.DB_PATH)
    return Path(db_path)


def get_connection(db_path=None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def read_conn(db_path=None):
    conn = get_connection(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_conn(db_path=None):
    with _write_lock:
        conn = get_connection(db_path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def log_event(conn, incident_id, event_type, message, direction="SYSTEM",
              status="INFO", timestamp=None):
    """Insert an audit-trail row into event_logs."""
    ts = timestamp or utc_now()
    cur = conn.execute(
        "INSERT INTO event_logs (incident_id, event_type, message, direction, status, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (incident_id, event_type, message, direction, status, ts),
    )
    return cur.lastrowid
