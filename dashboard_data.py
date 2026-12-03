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

Demand-adjusted average (demand_adjust.py, spec health_analysis.md): alongside the original
simple average every day also carries a confidence weight, consumption adequacy, solar
contribution ratio and demand-limited flag, and every date a confidence-weighted 7-day average
(`ma_wtd`) with its performance `health` (HEALTHY / WATCH / WARNING / INSUFFICIENT DATA /
NOT PRODUCING), a `diagnostic` ("DEMAND-LIMITED" or None) and a separate `data_status`
("DATA ERROR" or None). The original ma_short/ma_long and the legacy `status` stay unchanged
during the testing period. Thresholds: the `demand_adjustment:` section of health_config.yaml.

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
from pathlib import Path
from typing import Optional

import benchmark
import demand_adjust as da

CONFIG_PATH = Path(__file__).parent / "health_config.yaml"
MA_SHORT = 7
MA_LONG = 30
MIN_DAYS_SHORT = 3
MIN_DAYS_LONG = 7
DOWN_DAY_FRACTION = 0.10
COUNTED_QUALITY = ("full", "partial")


def load_adjust_config(path: Optional[Path] = None) -> dict:
    """demand_adjust settings: its DEFAULTS overridden by the `demand_adjustment:` section of
    health_config.yaml. A missing file, missing section or unreadable YAML gives the defaults."""
    try:
        import yaml
        data = yaml.safe_load((path or CONFIG_PATH).read_text()) or {}
        return da.load_config(data.get("demand_adjustment") or {})
    except Exception:
        return da.load_config()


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
        # SELECT * so a table from before the consumption columns still loads (the demand-
        # adjusted fields are then simply absent and every day keeps weight 1.0).
        cur = conn.execute("SELECT * FROM daily_plant_stats ORDER BY date_utc")
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in cur]


def adjust_plant(days: dict, dates: list, cfg: dict) -> tuple:
    """Demand-adjusted figures for one plant. `days` is {date: row}; returns
    ({date: classify_day result}, {date: adjusted-average result}) over every date in `dates`.

    The reference consumption for a day uses only earlier days whose consumption reading is
    present, of counted data quality and balance-valid, so a missing or DATA ERROR day never
    enters it. Days are classified in date order; the day itself is excluded from its own
    reference."""
    valid_cons = {}
    for d, r in days.items():
        if r.get("data_quality") not in cfg["counted_quality"]:
            continue
        bal = da.energy_balance(r.get("energy_kwh"), r.get("consumption_kwh"),
                                r.get("export_kwh"), r.get("import_kwh"), cfg)
        if bal["ok"]:
            valid_cons[d] = r["consumption_kwh"]

    cls = {}
    for d in dates:
        r = days.get(d)
        if r is None:
            continue
        bench = benchmark.yield_per_kwp(d.month)
        cls[d] = da.classify_day(r, d, da.reference_consumption(valid_cons, d, cfg), bench, cfg)

    obs = {d: {"sy": days[d]["specific_yield"], "weight": c["weight"], "valid": c["valid"]}
           for d, c in cls.items()}
    res = {}
    ever = False
    for d in dates:
        ever = ever or (d in cls and cls[d]["valid"])
        ma = da.weighted_ma(obs, d, cfg)
        health = da.health_status(ma, benchmark.yield_per_kwp(d.month), ever, cfg)
        window = [cls[d - timedelta(days=k)] for k in range(cfg["window_days"])
                  if (d - timedelta(days=k)) in cls]
        n_dl = sum(1 for c in window if c["demand_limited"])
        res[d] = {**ma, **health,
                  "diagnostic": da.FLAG_DEMAND_LIMITED if n_dl >= cfg["diagnostic_min_days"] else None,
                  "data_status": da.FLAG_DATA_ERROR if (d in cls and cls[d]["flag"] == da.FLAG_DATA_ERROR) else None}
    return cls, res


def build_payload(rows: list, now: Optional[datetime] = None, cfg: Optional[dict] = None) -> dict:
    """The full payload (see module docstring) from load_rows() output. `cfg` is the
    demand-adjustment settings (default: load_adjust_config())."""
    now = now or datetime.now(timezone.utc)
    cfg = cfg or load_adjust_config()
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
        cls, adj = adjust_plant(days, dates, cfg)
        series = []
        for d in dates:
            r = days.get(d)
            c, a = cls.get(d), adj[d]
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
                # demand-adjusted (None where the day has no row / no consumption data)
                "weight": _r(c["weight"]) if c else None,
                "adequacy": _r(c["adequacy"]) if c else None,
                "contribution": _r(c["contribution"]) if c else None,
                "demand_limited": c["demand_limited"] if c else None,
                "flag": c["flag"] if c else None,
                "consumption_kwh": _r(r.get("consumption_kwh"), 1) if r else None,
                "export_kwh": _r(r.get("export_kwh"), 1) if r else None,
                "ma_wtd": a["value"], "weight_sum": a["weight_sum"],
                "health": a["health"], "severity": a["severity"],
                "diagnostic": a["diagnostic"], "data_status": a["data_status"],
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

    Also the demand-adjusted fields of that day: ma_wtd (weighted 7-day average), weight_sum,
    health, severity, diagnostic, data_status (see module docstring); the legacy `status`
    below is unchanged.

    ma_short / ma_long: the 7-day and 30-day averages on that day; vs_bench: the 7-day average
    as a fraction of that day's benchmark (0.85 = 85 %); trend: change in the 7-day average over
    the last 7 days. status: 'good' (>= 85 % of benchmark), 'warning' (60-85 %), 'critical'
    (< 60 %); 'down' when the last day has no 7-day average although the plant produced earlier
    (fewer than MIN_DAYS_SHORT productive days in the last week, i.e. it has stopped
    producing); 'nodata' when it never had a counted day. A stale earlier average is never
    shown as current. Fields are None when unavailable."""
    empty = {"ma_short": None, "ma_long": None, "vs_bench": None, "trend": None, "as_of": None,
             "ma_wtd": None, "weight_sum": None, "health": da.INSUFFICIENT, "severity": None,
             "diagnostic": None, "data_status": None, "vs_bench_wtd": None}
    if not series:
        return {**empty, "status": "nodata"}
    last = series[-1]
    adj = {k: last.get(k) for k in ("ma_wtd", "weight_sum", "health", "severity",
                                    "diagnostic", "data_status")}
    adj["health"] = adj["health"] or da.INSUFFICIENT
    adj["vs_bench_wtd"] = (_r(adj["ma_wtd"] / last["bench"])
                           if adj["ma_wtd"] is not None and last["bench"] else None)
    if last["ma_short"] is None:
        ever = any(d["counted"] for d in series)
        return {**empty, **adj, "as_of": last["date"], "status": "down" if ever else "nodata"}
    ratio = last["ma_short"] / last["bench"] if last["bench"] else None
    prev = series[-8]["ma_short"] if len(series) >= 8 else None
    status = ("nodata" if ratio is None else "good" if ratio >= 0.85
              else "warning" if ratio >= 0.60 else "critical")
    return {
        **adj,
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


def compare(payload: dict) -> list:
    """Testing mode: each plant's original and weighted 7-day average side by side on its last
    day, [{name, date, ma_short, ma_wtd, delta, weight_sum, health, legacy_status, diagnostic}],
    for judging the new method against the old on real history."""
    out = []
    for p in payload["plants"]:
        if not p["days"]:
            continue
        last, s = p["days"][-1], p["summary"]
        delta = (round(last["ma_wtd"] - last["ma_short"], 3)
                 if last["ma_wtd"] is not None and last["ma_short"] is not None else None)
        out.append({"name": p["name"], "date": last["date"], "ma_short": last["ma_short"],
                    "ma_wtd": last["ma_wtd"], "delta": delta, "weight_sum": last["weight_sum"],
                    "health": s["health"], "legacy_status": s["status"],
                    "diagnostic": s["diagnostic"]})
    return out


def diagnose(rows: list, plant: str, last_days: int = 10, cfg: Optional[dict] = None) -> dict:
    """Day-by-day working of both 7-day averages for one plant (id, or a case-insensitive part of
    its name), for checking the demand adjustment against real history.

    Returns {name, rows: [one dict per day of the last `last_days`: date, pv, sy, consumption,
    reference, adequacy, contribution, import_kwh, export, balance, demand_limited, weight, flag,
    in_original, in_adjusted], original: str, adjusted: str} where the last two are the
    arithmetic of each average on the plant's last date. Raises LookupError for no/ambiguous
    match."""
    cfg = cfg or load_adjust_config()
    want = plant.strip().lower()
    names = {}
    for r in rows:
        names[r["plant_id"]] = r["plant_name"] or r["plant_id"]
    hits = [pid for pid, n in names.items() if pid.lower() == want] or \
           [pid for pid, n in names.items() if want in n.lower()]
    if len(hits) != 1:
        raise LookupError(f"{len(hits)} plants match {plant!r}: {sorted(names.values())}")
    pid = hits[0]
    days = {date.fromisoformat(r["date_utc"]): r for r in rows if r["plant_id"] == pid}
    dates = _dates(min(days), max(days))
    cls, adj = adjust_plant(days, dates, cfg)

    def in_original(d):
        r = days.get(d)
        return bool(r) and r.get("specific_yield") is not None \
            and r.get("data_quality") in COUNTED_QUALITY \
            and r["specific_yield"] >= DOWN_DAY_FRACTION * benchmark.yield_per_kwp(d.month)

    out = []
    for d in dates[-last_days:]:
        r, c = days.get(d), cls.get(d)
        out.append({
            "date": d.isoformat(), "pv": r and r.get("energy_kwh"), "sy": r and r.get("specific_yield"),
            "consumption": r and r.get("consumption_kwh"), "reference": c and c["reference"],
            "adequacy": c and c["adequacy"], "contribution": c and c["contribution"],
            "import_kwh": c and c["import_kwh"], "export": r and r.get("export_kwh"),
            "balance": None if not c else {True: "ok", False: "FAIL", None: "n/a"}[c["balance_ok"]],
            "demand_limited": bool(c and c["demand_limited"]), "weight": c["weight"] if c else None,
            "flag": c["flag"] if c else "NO ROW", "in_original": in_original(d),
            "in_adjusted": bool(c and c["valid"]),
        })
    end = dates[-1]
    win = [end - timedelta(days=k) for k in range(cfg["window_days"])]
    ov = [days[d]["specific_yield"] for d in win if in_original(d)]
    orig = (f"({' + '.join(f'{v:.3f}' for v in ov)}) / {len(ov)} = {sum(ov) / len(ov):.3f}"
            if len(ov) >= MIN_DAYS_SHORT else f"only {len(ov)} counted day(s) in the window: no average")
    terms = [(days[d]["specific_yield"], cls[d]["weight"]) for d in win if d in cls and cls[d]["valid"]]
    wsum = sum(w for _, w in terms)
    adjusted = (f"({' + '.join(f'{y:.3f}x{w:.2f}' for y, w in terms)}) / {wsum:.2f} = {adj[end]['value']}"
                if adj[end]["value"] is not None else
                f"sum(weights) = {wsum:.2f} < {cfg['min_effective_weight']}: {adj[end]['health']}")
    return {"name": names[pid], "end": end.isoformat(), "rows": out, "original": orig, "adjusted": adjusted}


if __name__ == "__main__":
    import argparse
    import storage
    ap = argparse.ArgumentParser(description="Compare the original and the demand-weighted "
                                             "7-day averages on the stored history.")
    ap.add_argument("--db", help="SQLite path (default: FS_DB_PATH or data/fleet.db).")
    ap.add_argument("--diagnose", metavar="PLANT",
                    help="Instead of the comparison, print the day-by-day working for one plant "
                         "(plant id or part of its name).")
    ap.add_argument("--days", type=int, default=10, help="With --diagnose: days to show.")
    args = ap.parse_args()
    conn = storage.connect_readonly(Path(args.db) if args.db else None)
    try:
        all_rows = load_rows(conn)
        table = [] if args.diagnose else compare(build_payload(all_rows))
    finally:
        conn.close()
    if args.diagnose:
        try:
            dg = diagnose(all_rows, args.diagnose, args.days)
        except LookupError as e:
            raise SystemExit(str(e))
        n = lambda v, nd=2: "-" if v is None else f"{v:.{nd}f}"
        print(f"{dg['name']} (to {dg['end']})")
        print(f"{'date':10} {'pv':>6} {'sy':>5} {'use':>6} {'ref':>6} {'adeq':>5} {'share':>5} {'imp':>6} "
              f"{'exp':>5} {'bal':>4} {'DL':>2} {'w':>4} {'orig':>4} {'adj':>3}  flag")
        for r in dg["rows"]:
            print(f"{r['date']} {n(r['pv'], 0):>6} {n(r['sy']):>5} {n(r['consumption'], 0):>6} "
                  f"{n(r['reference'], 0):>6} {n(r['adequacy']):>5} {n(r['contribution']):>5} "
                  f"{n(r['import_kwh'], 0):>6} {n(r['export'], 1):>5} {(r['balance'] or '-'):>4} "
                  f"{'Y' if r['demand_limited'] else 'n':>2} {n(r['weight']):>4} "
                  f"{'yes' if r['in_original'] else 'no':>4} {'yes' if r['in_adjusted'] else 'no':>3}  {r['flag']}")
        print("original =", dg["original"])
        print("adjusted =", dg["adjusted"])
        raise SystemExit(0)
    fmt = lambda v: "   -  " if v is None else f"{v:6.3f}"
    print(f"{'plant':34} {'date':10} {'simple':>6} {'weighted':>8} {'delta':>6} {'wsum':>5}  health / legacy / diagnostic")
    for t in table:
        print(f"{t['name'][:34]:34} {t['date']:10} {fmt(t['ma_short'])} {fmt(t['ma_wtd']):>8} "
              f"{fmt(t['delta'])} {t['weight_sum']:5.1f}  {t['health']} / {t['legacy_status']}"
              f"{' / ' + t['diagnostic'] if t['diagnostic'] else ''}")
