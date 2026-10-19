"""
SQLite persistence for the poller (phase 2).

The poller is the only writer. health_digest.py and heartbeat.py open the
DB read-only. Every public write function swallows its own exceptions: a
storage failure must never break a poll.

DB path: env FS_DB_PATH, default <project dir>/data/fleet.db.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("storage")

RETENTION_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS poll_runs (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL,
  success INTEGER NOT NULL,
  plants_ok INTEGER,
  plants_total INTEGER,
  error_code TEXT,
  error_detail TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY,
  run_id INTEGER REFERENCES poll_runs(id),
  ts_utc TEXT NOT NULL,
  plant_id TEXT NOT NULL,
  plant_name TEXT NOT NULL,
  active_power_kw REAL,
  day_energy_kwh REAL,
  grid_power_kw REAL,
  inverter_states TEXT,
  alarms TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap_plant_ts ON snapshots(plant_id, ts_utc);
CREATE INDEX IF NOT EXISTS idx_runs_ts ON poll_runs(ts_utc);
"""


def _iso(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_db_path() -> Path:
    env = os.environ.get("FS_DB_PATH")
    if env:
        return Path(env).expanduser()
    return Path(__file__).parent / "data" / "fleet.db"


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    """Open a read/write connection, creating the DB and schema if needed."""
    path = Path(path) if path else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


@contextlib.contextmanager
def session():
    """Connection that commits on success and is always closed."""
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def connect_readonly(path: Optional[Path] = None) -> sqlite3.Connection:
    """Read-only connection for the digest and heartbeat. Raises if the DB
    does not exist (they should not create it)."""
    path = Path(path) if path else get_db_path()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def classify_error(exc: BaseException) -> tuple:
    """Map a poll exception to (error_code, detail)."""
    import requests.exceptions as rex

    from client import FusionSolarAPIError

    if isinstance(exc, FusionSolarAPIError):
        return str(exc.fail_code), str(exc.message)[:300]
    if isinstance(exc, rex.Timeout):
        return "TIMEOUT", str(exc)[:300]
    if isinstance(exc, rex.ConnectionError):
        text = str(exc)
        if "Name or service not known" in text or "nodename nor servname" in text \
                or "Temporary failure in name resolution" in text:
            return "DNS", text[:300]
        return "CONNECTION", text[:300]
    if isinstance(exc, rex.RequestException):
        return "NETWORK", str(exc)[:300]
    return type(exc).__name__.upper(), str(exc)[:300]


def start_run(ts: Optional[datetime] = None) -> Optional[int]:
    """Open a poll_runs row (success=0 until finish_run). Returns its id,
    or None if storage failed."""
    try:
        with session() as conn:
            cur = conn.execute(
                "INSERT INTO poll_runs (ts_utc, success) VALUES (?, 0)", (_iso(ts),)
            )
            return cur.lastrowid
    except Exception:
        logger.exception("storage.start_run failed (poll continues)")
        return None


def record_snapshots(run_id: Optional[int], snapshots: dict, plant_names: dict,
                     ts: Optional[datetime] = None) -> None:
    """Write one snapshots row per plant from get_fleet_snapshot() output."""
    if run_id is None:
        return
    try:
        now = _iso(ts)
        rows = []
        for code, snap in snapshots.items():
            inverters = [
                {
                    "id": d.get("devId"),
                    "name": d.get("devName"),
                    "state": d.get("inverter_state"),
                    "state_code": d.get("inverter_state_code"),
                    "online": d.get("online"),
                    "power_kw": d.get("power_kw"),
                }
                for d in snap.get("devices", [])
                if d.get("category") == "pv"
            ]
            rows.append((
                run_id, now, code, plant_names.get(code, code),
                snap.get("pv_power_kw"), snap.get("day_energy_kwh"),
                snap.get("grid_power_kw"),
                json.dumps(inverters), json.dumps(snap.get("active_alarms", []), default=str),
            ))
        with session() as conn:
            conn.executemany(
                "INSERT INTO snapshots (run_id, ts_utc, plant_id, plant_name, "
                "active_power_kw, day_energy_kwh, grid_power_kw, inverter_states, alarms) "
                "VALUES (?,?,?,?,?,?,?,?,?)", rows,
            )
    except Exception:
        logger.exception("storage.record_snapshots failed (poll continues)")


def finish_run(run_id: Optional[int], success: bool, plants_ok: Optional[int] = None,
               plants_total: Optional[int] = None, error_code: Optional[str] = None,
               error_detail: Optional[str] = None) -> None:
    if run_id is None:
        return
    try:
        with session() as conn:
            conn.execute(
                "UPDATE poll_runs SET success=?, plants_ok=?, plants_total=?, "
                "error_code=?, error_detail=? WHERE id=?",
                (1 if success else 0, plants_ok, plants_total, error_code, error_detail, run_id),
            )
    except Exception:
        logger.exception("storage.finish_run failed (poll continues)")


def purge_old(days: int = RETENTION_DAYS) -> None:
    """Delete snapshots and poll_runs older than `days`."""
    try:
        cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=days))
        with session() as conn:
            n = conn.execute("DELETE FROM snapshots WHERE ts_utc < ?", (cutoff,)).rowcount
            m = conn.execute("DELETE FROM poll_runs WHERE ts_utc < ?", (cutoff,)).rowcount
        logger.info("Retention: removed %d snapshot(s), %d run(s) older than %d days.", n, m, days)
    except Exception:
        logger.exception("storage.purge_old failed")
