"""
SQLite persistence for the poller (phase 2).

The poller is the only writer. health_digest.py and heartbeat.py open the
DB read-only. Every public write function swallows its own exceptions: a
storage failure must never break a poll.

DB path: env FS_DB_PATH, default <project dir>/data/fleet.db.

Written by scheduler.run_report_job() on every poll (start_run, record_snapshots,
finish_run) and pruned by the scheduler's retention job (purge_old). Read by
health_digest.py and heartbeat.py through connect_readonly(). This module makes no
Huawei API calls; it only stores what client.get_fleet_snapshot() returned.

All timestamps are UTC text ("YYYY-MM-DDTHH:MM:SSZ", whole seconds), which sorts and
compares correctly as a string. UTC equals Africa/Accra, the plants' local time.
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

RETENTION_DAYS = 90  # purge_old() default: older snapshots and poll_runs are deleted

# poll_runs: one row per poll attempt, inserted with success=0 by start_run() and updated by
#   finish_run(), so a poll that crashed before finishing stays success=0 with no error_code.
#   plants_ok is the number of plants in the snapshot result; plants_total the number requested.
#   error_code is a classify_error() code or an API failCode as text.
# snapshots: one row per plant per successful poll (run_id links to poll_runs).
#   active_power_kw is the plant's PV power in kW (None when no inverter reported);
#   day_energy_kwh is the plant's energy since local midnight; grid_power_kw is signed:
#   NEGATIVE importing, POSITIVE exporting. inverter_states is a JSON list of the plant's
#   PV devices {id, name, state, state_code, online, power_kw}; alarms is a JSON list of the
#   active alarm dicts exactly as the API returned them.
# SQLite does not enforce the run_id foreign key unless PRAGMA foreign_keys is on, and this
# module never turns it on.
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
  day_use_energy_kwh REAL,
  day_export_energy_kwh REAL,
  inverter_states TEXT,
  alarms TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap_plant_ts ON snapshots(plant_id, ts_utc);
CREATE INDEX IF NOT EXISTS idx_runs_ts ON poll_runs(ts_utc);
"""


def _iso(dt: Optional[datetime] = None) -> str:
    """UTC timestamp text for `dt` (default now). `dt` must be timezone-aware UTC: the value
    is formatted as-is and given a literal "Z", with no conversion."""
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_db_path() -> Path:
    """The database file: $FS_DB_PATH (with ~ expanded) if set, else data/fleet.db next to this
    file. heartbeat.py derives its state file from this path too."""
    env = os.environ.get("FS_DB_PATH")
    if env:
        return Path(env).expanduser()
    return Path(__file__).parent / "data" / "fleet.db"


def connect(path: Optional[Path] = None) -> sqlite3.Connection:
    """Open a read/write connection, creating the DB and schema if needed.

    Creates the parent directory, switches the file to WAL mode (so the read-only digest and
    heartbeat can read while the poller writes) and runs SCHEMA, which is idempotent. The
    caller closes the connection; session() does that for the write functions."""
    path = Path(path) if path else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created (CREATE IF NOT EXISTS does not).
    day_use_energy_kwh / day_export_energy_kwh: the plant's consumption and grid export since
    local midnight, used by the demand-adjusted moving average. Older rows keep NULL."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
    for col in ("day_use_energy_kwh", "day_export_energy_kwh"):
        if col not in have:
            conn.execute(f"ALTER TABLE snapshots ADD COLUMN {col} REAL")
    conn.commit()


@contextlib.contextmanager
def session():
    """Connection that commits on success and is always closed. The `with conn` block commits
    if the body finishes and rolls back if it raises; the exception then propagates."""
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def connect_readonly(path: Optional[Path] = None) -> sqlite3.Connection:
    """Read-only connection for the digest and heartbeat. Raises if the DB
    does not exist (they should not create it).

    Opened with SQLite's mode=ro, so a write attempt fails. Rows come back as sqlite3.Row
    (access by column name). Unlike connect(), the schema is not created or checked.

    Raises:
        sqlite3.OperationalError: the file does not exist or cannot be opened."""
    path = Path(path) if path else get_db_path()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def classify_error(exc: BaseException) -> tuple:
    """Map a poll exception to (error_code, detail) for poll_runs.

    Codes: the API failCode as text for FusionSolarAPIError; "TIMEOUT", "DNS" (name lookup
    failed, matched on the message text), "CONNECTION", "NETWORK" for requests errors;
    otherwise the exception class name upper-cased. `detail` is cut to 300 characters. The
    scheduler records the "CONFIG" code itself for missing environment variables.
    health_digest.py reads these codes back to describe poll failures."""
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
    or None if storage failed.

    Args:
        ts: poll start time (UTC, aware); defaults to now. The scheduler passes its own
            start time so the run and its snapshots share one timestamp.

    A None id is accepted by record_snapshots and finish_run, which then do nothing."""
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
    """Write one snapshots row per plant from get_fleet_snapshot() output.

    Args:
        run_id: id from start_run(); None skips the write.
        snapshots: {stationCode: snapshot dict} as returned by get_fleet_snapshot().
        plant_names: {stationCode: display name}; a missing code falls back to the code.
        ts: timestamp for every row (the poll start), not the devices' own data time.

    All rows go in one transaction, so a failure writes none of them."""
    if run_id is None:
        return
    try:
        now = _iso(ts)
        rows = []
        for code, snap in snapshots.items():
            # Keep only PV (inverter) devices, reduced to the fields health_digest.py needs.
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
                snap.get("day_use_energy_kwh"), snap.get("day_export_energy_kwh"),
                json.dumps(inverters), json.dumps(snap.get("active_alarms", []), default=str),
            ))
        with session() as conn:
            conn.executemany(
                "INSERT INTO snapshots (run_id, ts_utc, plant_id, plant_name, "
                "active_power_kw, day_energy_kwh, grid_power_kw, day_use_energy_kwh, "
                "day_export_energy_kwh, inverter_states, alarms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows,
            )
    except Exception:
        logger.exception("storage.record_snapshots failed (poll continues)")


def finish_run(run_id: Optional[int], success: bool, plants_ok: Optional[int] = None,
               plants_total: Optional[int] = None, error_code: Optional[str] = None,
               error_detail: Optional[str] = None) -> None:
    """Close a poll_runs row: set success, how many plants were read (plants_ok of
    plants_total) and, on failure, the classify_error() code and detail. A None `run_id` does
    nothing; a storage error is logged and swallowed."""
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
    """Delete snapshots and poll_runs older than `days` (default RETENTION_DAYS, 90).

    Scheduled by scheduler.py. Compares the ts_utc text against a UTC cutoff. Failures are
    logged and swallowed. Snapshots are deleted first, then runs, in one transaction."""
    try:
        cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=days))
        with session() as conn:
            n = conn.execute("DELETE FROM snapshots WHERE ts_utc < ?", (cutoff,)).rowcount
            m = conn.execute("DELETE FROM poll_runs WHERE ts_utc < ?", (cutoff,)).rowcount
        logger.info("Retention: removed %d snapshot(s), %d run(s) older than %d days.", n, m, days)
    except Exception:
        logger.exception("storage.purge_old failed")
