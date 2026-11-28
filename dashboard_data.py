"""
Performance-dashboard data: per-plant moving averages built from daily_plant_stats.

Shared by dashboard_build.py (static page) and dashboard_app.py (FastAPI), so both show the
same numbers. Pure calculation over a read-only SQLite connection; no network, no writes.

Source: the daily_plant_stats table that rollup.py fills every night (kept indefinitely).
The metric is specific_yield, kWh per kWp per day, which makes plants of different sizes
comparable.

Which days count toward an average:
    - data_quality 'full' or 'partial' (a 'poor' day has too few polls to trust);
    - a yield of at least DOWN_DAY_FRACTION of that month's benchmark. Below that the plant was
      effectively down, and counting it as ~0 would drag the 7-day line down for a week after
      one outage. Down days still appear as dots on the chart; they just do not enter the mean.

Moving average: the mean of the counted days in the trailing N calendar days ending on that
date, shown only when at least MIN_DAYS counted days fall in the window (else None, so the line
has a gap instead of a misleading value from one or two days).

Payload shape (build_payload):
    {generated_utc, windows: {ma_short, ma_long}, date_min, date_max,
     plants: [{id, name, kwp, days: [{date, sy, counted, quality, energy_kwh, peak_kw, bench,
                                       ma_short, ma_long, fleet, fleet_ma}], summary: {...}}],
     fleet:  [{date, median, ma_short, ma_long}]}
Every plant has one entry per calendar date from the table's first to last date (gaps are
sy=None), so charts share one x-axis. `fleet` is the per-date median of counted plants' yields.
"""

from __future__ import annotations

import sqlite3
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import benchmark

MA_SHORT = 7
MA_LONG = 30
MIN_DAYS_SHORT = 3
MIN_DAYS_LONG = 7
DOWN_DAY_FRACTION = 0.10
COUNTED_QUALITY = ("full", "partial")


def _dates(first: date, last: date) -> list:
    """Every calendar date from first to last inclusive."""
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def _trailing_mean(values: dict, dates: list, window: int, min_days: int) -> dict:
    """{date: mean of values (a {date: float} of counted days) over the `window` calendar days
    ending on that date, or None if fewer than `min_days` counted days fall in it}."""
    out = {}
    for d in dates:
        vals = [values[d - timedelta(days=k)] for k in range(window)
                if (d - timedelta(days=k)) in values]
        out[d] = round(sum(vals) / len(vals), 3) if len(vals) >= min_days else None
    return out


def _r(value: Optional[float], nd: int = 3) -> Optional[float]:
    return None if value is None else round(value, nd)


def load_rows(conn: sqlite3.Connection) -> list:
    """All daily_plant_stats rows as dicts, oldest first; [] when the table does not exist yet
    (the rollup has never run) or is empty."""
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            "SELECT date_utc, plant_id, plant_name, kwp, energy_kwh, peak_power_kw, "
            "specific_yield, data_quality FROM daily_plant_stats ORDER BY date_utc")
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in cur]


def build_payload(rows: list, now: Optional[datetime] = None) -> dict:
    """The full payload (see module docstring) from load_rows() output."""
    now = now or datetime.now(timezone.utc)
    base = {
        "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "windows": {"ma_short": MA_SHORT, "ma_long": MA_LONG},
        "date_min": None, "date_max": None, "plants": [], "fleet": [],
    }
    if not rows:
        return base

    parsed = [(date.fromisoformat(r["date_utc"]), r) for r in rows]
    first = min(d for d, _ in parsed)
    last = max(d for d, _ in parsed)
    dates = _dates(first, last)
    base["date_min"], base["date_max"] = first.isoformat(), last.isoformat()

    by_plant: dict = {}
    for d, r in parsed:
        by_plant.setdefault(r["plant_id"], {})[d] = r

    def counts(d: date, r: dict) -> bool:
        sy = r.get("specific_yield")
        if sy is None or r.get("data_quality") not in COUNTED_QUALITY:
            return False
        return sy >= DOWN_DAY_FRACTION * benchmark.yield_per_kwp(d.month)

    counted = {pid: {d: r["specific_yield"] for d, r in days.items() if counts(d, r)}
               for pid, days in by_plant.items()}

    # Fleet median per date over the plants that counted that day.
    fleet_median = {}
    for d in dates:
        vals = [c[d] for c in counted.values() if d in c]
        if vals:
            fleet_median[d] = statistics.median(vals)
    fleet_short = _trailing_mean(fleet_median, dates, MA_SHORT, MIN_DAYS_SHORT)
    fleet_long = _trailing_mean(fleet_median, dates, MA_LONG, MIN_DAYS_LONG)
    base["fleet"] = [{"date": d.isoformat(), "median": _r(fleet_median.get(d)),
                      "ma_short": fleet_short[d], "ma_long": fleet_long[d]} for d in dates]

    plants = []
    for pid, days in by_plant.items():
        newest = days[max(days)]
        short = _trailing_mean(counted[pid], dates, MA_SHORT, MIN_DAYS_SHORT)
        long_ = _trailing_mean(counted[pid], dates, MA_LONG, MIN_DAYS_LONG)
        series = []
        for d in dates:
            r = days.get(d)
            series.append({
                "date": d.isoformat(),
                "sy": _r(r["specific_yield"]) if r else None,
                "counted": d in counted[pid],
                "quality": r["data_quality"] if r else None,
                "energy_kwh": _r(r["energy_kwh"], 1) if r else None,
                "peak_kw": _r(r["peak_power_kw"], 1) if r else None,
                "bench": benchmark.yield_per_kwp(d.month),
                "ma_short": short[d], "ma_long": long_[d],
                "fleet": _r(fleet_median.get(d)),
                "fleet_ma": fleet_short[d],
            })
        plants.append({
            "id": pid, "name": newest["plant_name"] or pid, "kwp": newest["kwp"],
            "days": series, "summary": summarise(series),
        })
    plants.sort(key=lambda p: p["name"].lower())
    base["plants"] = plants
    return base


def summarise(series: list) -> dict:
    """Headline figures for one plant's day list, judged as of its LAST day.

    ma_short / ma_long: the 7-day and 30-day averages on that day; vs_bench: the 7-day average
    as a fraction of that day's benchmark (0.85 = 85 %); trend: change in the 7-day average over
    the last 7 days. status: 'good' (>= 85 % of benchmark), 'warning' (60-85 %), 'critical'
    (< 60 %); 'down' when the last day has no 7-day average although the plant produced earlier
    (fewer than MIN_DAYS_SHORT productive days in the last week, i.e. it has stopped
    producing); 'nodata' when it never had a counted day. A stale earlier average is never
    shown as current. Fields are None when unavailable."""
    empty = {"ma_short": None, "ma_long": None, "vs_bench": None, "trend": None, "as_of": None}
    if not series:
        return {**empty, "status": "nodata"}
    last = series[-1]
    if last["ma_short"] is None:
        ever = any(d["counted"] for d in series)
        return {**empty, "as_of": last["date"], "status": "down" if ever else "nodata"}
    ratio = last["ma_short"] / last["bench"] if last["bench"] else None
    prev = series[-8]["ma_short"] if len(series) >= 8 else None
    status = ("nodata" if ratio is None else "good" if ratio >= 0.85
              else "warning" if ratio >= 0.60 else "critical")
    return {
        "ma_short": last["ma_short"], "ma_long": last["ma_long"],
        "vs_bench": _r(ratio), "as_of": last["date"],
        "trend": _r(last["ma_short"] - prev) if prev is not None else None,
        "status": status,
    }


def slice_payload(payload: dict, plant_ids: Optional[list] = None,
                  start: Optional[str] = None, end: Optional[str] = None) -> dict:
    """The payload narrowed to some plants and/or a date range (ISO strings, inclusive).

    The moving averages were computed over the full history, so a range that starts mid-way
    still shows correct values from its first day. `all_plants` always lists every plant
    (id, name) so a selector can offer them whatever the filter. Summaries are recomputed on
    the slice, so they describe its last day."""
    def keep(d: str) -> bool:
        return (start is None or d >= start) and (end is None or d <= end)

    wanted = set(plant_ids) if plant_ids else None
    out = dict(payload)
    out["all_plants"] = [{"id": p["id"], "name": p["name"]} for p in payload["plants"]]
    out["plants"] = []
    for p in payload["plants"]:
        if wanted is not None and p["id"] not in wanted:
            continue
        days = [d for d in p["days"] if keep(d["date"])]
        out["plants"].append({**p, "days": days, "summary": summarise(days)})
    out["fleet"] = [d for d in payload["fleet"] if keep(d["date"])]
    if out["fleet"]:
        out["date_min"], out["date_max"] = out["fleet"][0]["date"], out["fleet"][-1]["date"]
    return out
