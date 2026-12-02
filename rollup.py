"""
Daily per-plant rollup (phase 3, task 1): one row per plant per UTC day in the
daily_plant_stats table of fleet.db.

snapshots are pruned after 90 days (storage.RETENTION_DAYS); these rows are tiny and kept
forever, so they give the Phase 3 analyst a plant's own typical behaviour (energy, peak,
specific yield, standing against the fleet) over a much longer window than the raw history.

Reuses health_digest's own energy, kWp-matching and schedule logic, so a rollup number agrees
with what the digest showed that evening. Makes no network or Huawei API calls.

Usage (run as the poller's user; this is the only writer besides the poller):
    python rollup.py                          # roll up yesterday (UTC)
    python rollup.py --date 2026-10-30        # one specific day
    python rollup.py --backfill               # every complete day found in snapshots
    python rollup.py --backfill --from 2026-10-01 --to 2026-10-31
    python rollup.py --date 2026-11-04 --include-today   # today, only once polling has ended

Re-running a day replaces its rows (idempotent). Today is skipped unless --include-today,
because a partial day would be stored as if it were complete.

data_quality tells the analyst whether a low number is the plant or the poller:
  full     the plant has >= 90 % of the day's scheduled polls
  partial  60-90 %, or the last reading is more than 2 h before the last scheduled poll
           (a late-day outage understates energy even when coverage is high)
  poor     < 60 %, or no usable energy figure
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import health_digest as hd
import storage

logger = logging.getLogger("rollup")

HERE = Path(__file__).parent

FULL_COVERAGE = 0.90     # share of scheduled polls a plant must have for 'full'
PARTIAL_COVERAGE = 0.60  # below this the day is 'poor'
TAIL_GAP_HOURS = 2.0     # last reading this far before the last scheduled poll -> at most 'partial'

# date_utc is the UTC calendar day (= Africa/Accra). fleet_relative is the plant's specific
# yield divided by that day's median specific yield over plants that produced (same rule as the
# digest, so a dead plant does not drag the reference down). peak_* come from the plant's
# highest recorded power reading that day. snapshots_count is the plant's successful readings.
SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_plant_stats (
  date_utc TEXT NOT NULL,
  plant_id TEXT NOT NULL,
  plant_name TEXT,
  kwp REAL,
  energy_kwh REAL,
  peak_power_kw REAL,
  peak_time_utc TEXT,
  specific_yield REAL,
  fleet_relative REAL,
  snapshots_count INTEGER,
  expected_polls INTEGER,
  data_quality TEXT,
  consumption_kwh REAL,
  export_kwh REAL,
  import_kwh REAL,
  PRIMARY KEY (date_utc, plant_id)
);
"""


NEW_COLUMNS = ("consumption_kwh", "export_kwh", "import_kwh")


def migrate(conn: sqlite3.Connection) -> None:
    """Add the consumption/export/import columns to a daily_plant_stats created before them.
    consumption_kwh and export_kwh are the day's last readings of the API's day_use_energy /
    day_on_grid_energy counters (NULL for days polled before they were stored); import_kwh is an
    independently metered import and stays NULL unless something supplies it."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(daily_plant_stats)")}
    for col in NEW_COLUMNS:
        if col not in have:
            conn.execute(f"ALTER TABLE daily_plant_stats ADD COLUMN {col} REAL")
    conn.commit()


def day_counters(conn: sqlite3.Connection, day: datetime) -> dict:
    """{plant_id: {"consumption": kWh|None, "export": kWh|None}} for one UTC day: the highest
    value of each since-midnight counter among the day's successful polls (the counters only
    grow, so the maximum is the end-of-day total and a mid-day reset does not lose the day).
    Empty if the snapshots table predates those columns."""
    try:
        cur = conn.execute(
            "SELECT s.plant_id, MAX(s.day_use_energy_kwh), MAX(s.day_export_energy_kwh) "
            "FROM snapshots s JOIN poll_runs p ON p.id = s.run_id WHERE p.success = 1 "
            "AND s.ts_utc >= ? AND s.ts_utc <= ? GROUP BY s.plant_id",
            (hd.iso(day), hd.iso(day + timedelta(days=1) - timedelta(seconds=1))))
    except sqlite3.OperationalError:
        return {}
    return {r[0]: {"consumption": r[1], "export": r[2]} for r in cur}


def schedule_times(day: datetime, cfg: dict) -> list:
    """The scheduled poll times (UTC datetimes) for `day`, weekday or weekend rule from
    health_config.yaml's poll_schedule (which mirrors scheduler.py)."""
    rule = cfg["poll_schedule"]["weekend" if day.weekday() >= 5 else "weekday"]
    h0, h1 = rule["hours"]
    return [day.replace(hour=h, minute=m) for h in range(h0, h1 + 1)
            for m in range(0, 60, rule["minute_step"])]


def quality(count: int, times: list, last_ts: Optional[datetime], energy: Optional[float]) -> str:
    """'full' | 'partial' | 'poor' from poll coverage; see the module docstring."""
    expected = len(times)
    if energy is None or not expected:
        return "poor"
    cov = count / expected
    if cov < PARTIAL_COVERAGE:
        return "poor"
    if cov < FULL_COVERAGE:
        return "partial"
    if last_ts is not None and (times[-1] - last_ts).total_seconds() > TAIL_GAP_HOURS * 3600:
        return "partial"
    return "full"


def compute_day(conn: sqlite3.Connection, day: datetime, cfg: dict, plants_cfg: dict) -> list:
    """Rollup rows (dicts) for one UTC day; empty if no plant has a successful snapshot.

    `day` is midnight UTC (aware). Energy uses health_digest.energy_today (the API's day
    counter when sane, else integrated power)."""
    series = hd.load_series(conn, day, day + timedelta(days=1) - timedelta(seconds=1))
    if not series:
        return []
    times = schedule_times(day, cfg)
    kwp = {pid: hd.match_kwp(pid, rows[-1]["name"], plants_cfg) for pid, rows in series.items()}

    per = {}
    for pid, rows in series.items():
        energy = hd.energy_today(rows)
        k = kwp[pid]
        per[pid] = {"energy": energy, "sy": (energy / k) if (energy is not None and k) else None}
    ys = [m["sy"] for m in per.values() if m["sy"]]
    median_sy = statistics.median(ys) if ys else None

    counters = day_counters(conn, day)
    out = []
    for pid, rows in sorted(series.items()):
        m = per[pid]
        c = counters.get(pid, {})
        powered = [x for x in rows if x["power"] is not None]
        peak = max(powered, key=lambda x: x["power"]) if powered else None
        out.append({
            "date_utc": day.strftime("%Y-%m-%d"),
            "plant_id": pid,
            "plant_name": rows[-1]["name"],
            "kwp": kwp[pid],
            "energy_kwh": hd.r(m["energy"], 2),
            "peak_power_kw": hd.r(peak["power"], 2) if peak else None,
            "peak_time_utc": hd.iso(peak["ts"]) if peak else None,
            "specific_yield": hd.r(m["sy"], 3),
            "fleet_relative": hd.r(m["sy"] / median_sy, 3) if (m["sy"] is not None and median_sy) else None,
            "snapshots_count": len(rows),
            "expected_polls": len(times),
            "data_quality": quality(len(rows), times, rows[-1]["ts"], m["energy"]),
            "consumption_kwh": hd.r(c.get("consumption"), 2),
            "export_kwh": hd.r(c.get("export"), 2),
            "import_kwh": None,
        })
    return out


def write_rows(conn: sqlite3.Connection, rows: list) -> None:
    """Upsert rows into daily_plant_stats in one transaction (a rerun replaces the day)."""
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_plant_stats (date_utc, plant_id, plant_name, kwp, "
            "energy_kwh, peak_power_kw, peak_time_utc, specific_yield, fleet_relative, "
            "snapshots_count, expected_polls, data_quality, consumption_kwh, export_kwh, "
            "import_kwh) VALUES "
            "(:date_utc, :plant_id, :plant_name, :kwp, :energy_kwh, :peak_power_kw, "
            ":peak_time_utc, :specific_yield, :fleet_relative, :snapshots_count, "
            ":expected_polls, :data_quality, :consumption_kwh, :export_kwh, :import_kwh)", rows)


def snapshot_days(conn: sqlite3.Connection) -> list:
    """Every UTC date (as a date) that has at least one snapshot from a successful poll."""
    cur = conn.execute("SELECT DISTINCT substr(s.ts_utc, 1, 10) FROM snapshots s "
                       "JOIN poll_runs p ON p.id = s.run_id WHERE p.success = 1 ORDER BY 1")
    return [date.fromisoformat(r[0]) for r in cur]


def midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="YYYY-MM-DD (UTC) to roll up; default yesterday.")
    ap.add_argument("--backfill", action="store_true", help="Roll up every day found in snapshots.")
    ap.add_argument("--from", dest="d_from", help="With --backfill: first date.")
    ap.add_argument("--to", dest="d_to", help="With --backfill: last date.")
    ap.add_argument("--include-today", action="store_true", help="Allow rolling up the current UTC day.")
    ap.add_argument("--db", help="SQLite path (default: FS_DB_PATH or data/fleet.db).")
    ap.add_argument("--config", default=str(HERE / "health_config.yaml"))
    ap.add_argument("--plants", default=str(HERE / "plants.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="Compute and print, write nothing.")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

    cfg = hd.load_yaml(Path(args.config))
    plants_cfg = hd.load_yaml(Path(args.plants))
    today = datetime.now(timezone.utc).date()

    path = Path(args.db) if args.db else storage.get_db_path()
    if not path.exists():
        logger.error("database not found: %s", path)
        return 1
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        migrate(conn)

        if args.backfill:
            days = snapshot_days(conn)
            if args.d_from:
                days = [d for d in days if d >= date.fromisoformat(args.d_from)]
            if args.d_to:
                days = [d for d in days if d <= date.fromisoformat(args.d_to)]
        else:
            days = [date.fromisoformat(args.date) if args.date else today - timedelta(days=1)]

        total = 0
        for d in days:
            if d >= today and not args.include_today:
                logger.info("skip %s: not a complete day (use --include-today)", d)
                continue
            rows = compute_day(conn, midnight(d), cfg, plants_cfg)
            if not rows:
                logger.warning("%s: no snapshots, nothing to roll up", d)
                continue
            if args.dry_run:
                print(json.dumps(rows, indent=2))
            else:
                write_rows(conn, rows)
            q = {k: sum(1 for r in rows if r["data_quality"] == k) for k in ("full", "partial", "poor")}
            logger.info("%s: %d plants (%s)", d, len(rows), ", ".join(f"{n} {k}" for k, n in q.items()))
            total += len(rows)
        logger.info("done: %d row(s) %s", total, "computed" if args.dry_run else "written")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
