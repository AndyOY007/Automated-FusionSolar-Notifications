#!/usr/bin/env python3
"""
Deterministic fleet health engine (phase 2).

Reads the SQLite DB written by the poller (read-only, no network calls) and
prints ONE JSON document to stdout. Hermes narrates that JSON; every number,
threshold and status decision is made here.

Usage:
    python health_digest.py --since-midnight [--now ISO] [--db PATH] [--pretty]

Exit code is 0 even when plants are unhealthy. Logs go to stderr.
All times are UTC, which equals Africa/Accra (no DST).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

import storage

logger = logging.getLogger("health_digest")

HERE = Path(__file__).parent
SEVERITY = {1: "Critical", 2: "Major", 3: "Minor", 4: "Warning"}
RANK = {"OK": 0, "WATCH": 1, "ACTION": 2}


# ─────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────

def parse_ts(text: str) -> datetime:
    return datetime.strptime(text.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone.utc
    )


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def minutes_of_day(dt: datetime) -> float:
    return dt.hour * 60 + dt.minute + dt.second / 60.0


def r(value: Optional[float], nd: int = 2) -> Optional[float]:
    return None if value is None else round(value, nd)


def load_yaml(path: Path) -> dict:
    with open(path) as fh:
        return yaml.safe_load(fh) or {}


# ─────────────────────────────────────────────────────────────────────
# poller health
# ─────────────────────────────────────────────────────────────────────

def last_scheduled_poll(now: datetime, cfg: dict) -> tuple:
    """Most recent scheduled poll time <= now, plus the stale threshold (min)
    for that day type. Mirrors SCHEDULE_CONFIG in scheduler.py."""
    sched = cfg["poll_schedule"]
    for back in range(0, 4):
        day = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        rule = sched["weekend" if day.weekday() >= 5 else "weekday"]
        h0, h1 = rule["hours"]
        step = rule["minute_step"]
        times = [
            day.replace(hour=h, minute=m)
            for h in range(h0, h1 + 1)
            for m in range(0, 60, step)
        ]
        times = [t for t in times if t <= now]
        if times:
            return times[-1], rule["stale_minutes"]
    return now, sched["weekday"]["stale_minutes"]


def poller_state(runs: list, now: datetime, cfg: dict) -> dict:
    """runs: poll_runs rows (dicts), newest first."""
    finished = []
    for run in runs:
        ts = parse_ts(run["ts_utc"])
        if run["success"]:
            finished.append(run)
        elif run["error_code"] is None and (now - ts) < timedelta(minutes=10):
            continue  # poll still in progress
        else:
            finished.append(run)

    last_ok = next((x for x in finished if x["success"]), None)
    recent = finished[: cfg["consecutive_failures"]]
    all_failed = len(recent) == cfg["consecutive_failures"] and not any(x["success"] for x in recent)
    failures = sum(1 for x in recent if not x["success"])
    last_err = next((x["error_code"] or "INCOMPLETE" for x in finished if not x["success"]), None)

    stale = False
    reason = None
    if last_ok is None:
        stale, reason = True, "no successful poll recorded"
    else:
        ref, limit = last_scheduled_poll(now, cfg)
        if parse_ts(last_ok["ts_utc"]) < ref - timedelta(minutes=limit):
            stale, reason = True, f"last successful poll {last_ok['ts_utc']}"
    if all_failed:
        stale, reason = True, f"last {cfg['consecutive_failures']} polls failed"

    return {
        "data_stale": stale,
        "all_failed": all_failed,
        "stale_reason": reason,
        "last_success_utc": last_ok["ts_utc"] if last_ok else None,
        "recent_failures": failures,
        "last_error_code": last_err,
    }


# ─────────────────────────────────────────────────────────────────────
# energy model
# ─────────────────────────────────────────────────────────────────────

def expected_total_kwh(kwp: float, cfg: dict) -> float:
    return kwp * cfg["psh"] * cfg["efficiency"]


def expected_kwh_to(kwp: float, t: datetime, cfg: dict) -> float:
    """Half-sine daylight shape; full-day integral = kWp * PSH * efficiency."""
    h0, h1 = cfg["daylight"]["start_hour"], cfg["daylight"]["end_hour"]
    hour = minutes_of_day(t) / 60.0
    if hour <= h0:
        return 0.0
    if hour >= h1:
        return expected_total_kwh(kwp, cfg)
    frac = (1 - math.cos(math.pi * (hour - h0) / (h1 - h0))) / 2
    return expected_total_kwh(kwp, cfg) * frac


def integrate_kwh(rows: list) -> Optional[float]:
    pts = [(x["ts"], x["power"]) for x in rows if x["power"] is not None]
    if len(pts) < 2:
        return None
    total = 0.0
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        hours = (t1 - t0).total_seconds() / 3600.0
        if hours <= 2:  # ignore outages longer than 2h
            total += (p0 + p1) / 2 * hours
    return total


def energy_today(rows: list) -> Optional[float]:
    vals = [x["day_energy"] for x in rows if x["day_energy"] is not None]
    if vals:
        if vals[-1] >= max(vals) - 0.5:
            return vals[-1]
        logger.info("day_energy reset detected; integrating power instead")
    return integrate_kwh(rows)


# ─────────────────────────────────────────────────────────────────────
# data loading
# ─────────────────────────────────────────────────────────────────────

def load_runs(conn: sqlite3.Connection, now: datetime) -> list:
    cur = conn.execute(
        "SELECT id, ts_utc, success, error_code FROM poll_runs "
        "WHERE ts_utc <= ? ORDER BY ts_utc DESC, id DESC LIMIT 50", (iso(now),)
    )
    return [dict(row) for row in cur]


def load_series(conn: sqlite3.Connection, midnight: datetime, now: datetime) -> dict:
    cur = conn.execute(
        "SELECT s.ts_utc, s.plant_id, s.plant_name, s.active_power_kw, s.day_energy_kwh, "
        "s.grid_power_kw, s.inverter_states, s.alarms FROM snapshots s "
        "JOIN poll_runs p ON p.id = s.run_id WHERE p.success = 1 AND s.ts_utc >= ? AND s.ts_utc <= ? "
        "ORDER BY s.ts_utc", (iso(midnight), iso(now)),
    )
    series: dict = {}
    for row in cur:
        series.setdefault(row["plant_id"], []).append({
            "ts": parse_ts(row["ts_utc"]),
            "name": row["plant_name"],
            "power": row["active_power_kw"],
            "day_energy": row["day_energy_kwh"],
            "grid": row["grid_power_kw"],
            "inverters": json.loads(row["inverter_states"] or "[]"),
            "alarms": json.loads(row["alarms"] or "[]"),
        })
    return series


def match_kwp(plant_id: str, name: str, plants_cfg: dict) -> Optional[float]:
    for p in plants_cfg.get("plants", []):
        if p.get("id") and p["id"] == plant_id:
            return float(p["kwp"])
    for p in plants_cfg.get("plants", []):
        if p.get("name", "").strip().lower() == name.strip().lower():
            return float(p["kwp"])
    return None


# ─────────────────────────────────────────────────────────────────────
# metrics at a point in time (used for "now" and for the prior evaluation)
# ─────────────────────────────────────────────────────────────────────

def metrics_at(series: dict, kwp: dict, t: datetime, cfg: dict) -> dict:
    per: dict = {}
    for pid, rows in series.items():
        upto = [x for x in rows if x["ts"] <= t]
        energy = energy_today(upto) if upto else None
        k = kwp.get(pid)
        sy = energy / k if (energy is not None and k) else None
        per[pid] = {"energy": energy, "sy": sy, "perf": None, "fleet_rel": None}

    # Plants producing nothing (offline) must not drag the reference down.
    ys = [m["sy"] for m in per.values() if m["sy"]]
    median_sy = statistics.median(ys) if ys else None
    hour = minutes_of_day(t) / 60.0
    for pid, m in per.items():
        if m["sy"] is not None and median_sy:
            m["fleet_rel"] = m["sy"] / median_sy
        k = kwp.get(pid)
        if k and m["energy"] is not None and hour >= 9:
            exp = expected_kwh_to(k, t, cfg)
            if exp > 0:
                m["perf"] = m["energy"] / exp
    perfs = [m["perf"] for m in per.values() if m["perf"]]
    fleet_perf = statistics.median(perfs) if len(perfs) >= 2 else None
    return {
        "per": per,
        "median_sy": median_sy,
        "fleet_perf": fleet_perf,
        "weather": fleet_perf is not None and fleet_perf < cfg["weather_fleet_ratio"],
    }


def soft_flags(m: dict, t: datetime, cfg: dict, weather: bool) -> dict:
    """Which soft yield conditions hold for one plant's metrics at time t."""
    mod = minutes_of_day(t)
    win = cfg["eval_window"]
    in_window = win["start_hour"] * 60 <= mod <= win["end_hour"] * 60
    out = {"fleet_rel": False, "perf": False}
    if not in_window:
        return out
    if mod >= cfg["fleet_relative_after_hour"] * 60 and m["fleet_rel"] is not None:
        out["fleet_rel"] = m["fleet_rel"] < cfg["fleet_relative_watch"]
    if mod >= cfg["perf_ratio_after_hour"] * 60 and m["perf"] is not None and not weather:
        out["perf"] = m["perf"] < cfg["perf_ratio_watch"]
    return out


def prior_time(now: datetime, after_hour: int, cfg: dict) -> Optional[datetime]:
    """Time of the previous evaluation for a soft condition. Clamped to the
    first moment the condition is evaluated; None if that is too recent to
    count as a separate evaluation."""
    prior = now - timedelta(minutes=cfg["persistence_minutes"])
    earliest = now.replace(hour=after_hour, minute=0, second=0, microsecond=0)
    if prior < earliest:
        prior = earliest
    return prior if (now - prior) >= timedelta(minutes=30) else None


# ─────────────────────────────────────────────────────────────────────
# inverters and alarms
# ─────────────────────────────────────────────────────────────────────

def classify_inverter(inv: dict, cfg: dict) -> str:
    code, online = inv.get("state_code"), inv.get("online")
    if code in cfg["fault_state_codes"]:
        return "fault"
    if online is False or code in cfg["offline_state_codes"]:
        return "offline"
    if code is None and online is None:
        return "null_state"
    return "running"


def summarise_alarms(raw_alarms: list) -> list:
    out = []
    for a in raw_alarms:
        lev = a.get("lev")
        try:
            lev = int(lev)
        except (TypeError, ValueError):
            lev = None
        raised = a.get("raiseTime")
        since = None
        if raised:
            try:
                since = iso(datetime.fromtimestamp(float(raised) / 1000, tz=timezone.utc))
            except (TypeError, ValueError, OSError):
                since = None
        out.append({
            "name": a.get("alarmName"),
            "severity": SEVERITY.get(lev, str(a.get("lev"))),
            "level": lev,
            "since": since,
        })
    return out


# ─────────────────────────────────────────────────────────────────────
# main evaluation
# ─────────────────────────────────────────────────────────────────────

def build_digest(conn: Optional[sqlite3.Connection], now: datetime, cfg: dict, plants_cfg: dict) -> dict:
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    runs = load_runs(conn, now) if conn else []
    poller = poller_state(runs, now, cfg)
    series = load_series(conn, midnight, now) if conn else {}

    names = {pid: rows[-1]["name"] for pid, rows in series.items()}
    kwp = {pid: match_kwp(pid, names[pid], plants_cfg) for pid in series}
    # configured plants that never appeared today (matched by name only)
    seen_names = {n.strip().lower() for n in names.values()}
    missing_cfg = [
        p for p in plants_cfg.get("plants", [])
        if p.get("id") not in series and p.get("name", "").strip().lower() not in seen_names
    ]

    cur = metrics_at(series, kwp, now, cfg)
    weather = cur["weather"]
    fleet_latest = max((rows[-1]["ts"] for rows in series.values()), default=None)

    mod = minutes_of_day(now)
    win = cfg["eval_window"]
    in_window = win["start_hour"] * 60 <= mod <= win["end_hour"] * 60

    # prior evaluations for soft-condition persistence
    prior_fr_t = prior_time(now, cfg["fleet_relative_after_hour"], cfg)
    prior_pf_t = prior_time(now, cfg["perf_ratio_after_hour"], cfg)
    prior_fr = metrics_at(series, kwp, prior_fr_t, cfg) if prior_fr_t else None
    prior_pf = metrics_at(series, kwp, prior_pf_t, cfg) if prior_pf_t else None

    # fleet "is producing" reference, from latest power per plant
    spec_power = [
        rows[-1]["power"] / kwp[pid] for pid, rows in series.items()
        if kwp.get(pid) and rows[-1]["power"] is not None
    ]
    fleet_producing = bool(spec_power) and statistics.median(spec_power) > cfg["fleet_producing_frac_of_kwp"]
    median_spec_power = statistics.median(spec_power) if spec_power else None

    plants_out = []
    for pid, rows in sorted(series.items(), key=lambda kv: names[kv[0]].lower()):
        latest = rows[-1]
        k = kwp.get(pid)
        m = cur["per"][pid]
        action: list = []
        watch: list = []
        notes: list = []

        if k is None:
            notes.append("kWp not configured; yield checks skipped")

        # --- peak
        powered = [x for x in rows if x["power"] is not None]
        peak = max(powered, key=lambda x: x["power"]) if powered else None

        # --- inverters
        counts = {"running": 0, "offline": 0, "fault": 0, "null_state": 0}
        for inv in latest["inverters"]:
            counts[classify_inverter(inv, cfg)] += 1
        total_inv = sum(counts.values())
        if counts["fault"]:
            action.append(f"inverter fault: {counts['fault']} of {total_inv}")
        if in_window and total_inv:
            if counts["running"] == 0 and counts["fault"] == 0:
                action.append(f"all inverters offline: {counts['offline'] + counts['null_state']} of {total_inv}")
            else:
                if counts["offline"]:
                    watch.append(f"offline inverters: {counts['offline']} of {total_inv}")
                if counts["null_state"]:
                    watch.append(f"inverters with no state reported: {counts['null_state']} of {total_inv}")

        # --- alarms
        alarms = summarise_alarms(latest["alarms"])
        crit = [a for a in alarms if a["level"] in (1, 2)]
        minor = [a for a in alarms if a["level"] == 3]
        if crit:
            action.append("active {} alarm: {}".format(
                crit[0]["severity"].lower(), "; ".join(sorted({str(a["name"]) for a in crit}))))
        if minor:
            watch.append("active minor alarm: {}".format("; ".join(sorted({str(a["name"]) for a in minor}))))

        # --- zero output while the fleet produces
        n = cfg["zero_consecutive"]
        if in_window and fleet_producing and len(rows) >= n:
            zero_limit = (cfg["zero_power_frac_of_kwp"] * k) if k else 0.05
            tail = rows[-n:]
            if all(x["power"] is not None and x["power"] <= zero_limit for x in tail) \
                    and all(win["start_hour"] * 60 <= minutes_of_day(x["ts"]) <= win["end_hour"] * 60 for x in tail):
                action.append(
                    f"zero output for {n} consecutive snapshots (latest {latest['power']} kW) "
                    f"while fleet median is {median_spec_power:.2f} kW/kWp"
                )

        # --- end of day: a plant that produced almost nothing while the fleet did.
        # Runs only after the evaluation window, where the live offline/zero
        # checks no longer apply (they were blind to e.g. an all-day outage seen at 18:05).
        if mod > win["end_hour"] * 60 and k and m["energy"] is not None \
                and cur["median_sy"] is not None \
                and cur["median_sy"] >= cfg["end_of_day_fleet_min_yield"] \
                and m["energy"] <= cfg["end_of_day_zero_yield"] * k:
            action.append(
                f"no energy produced today ({m['energy']:.1f} kWh) while fleet median "
                f"specific yield is {cur['median_sy']:.2f} kWh/kWp"
            )

        # --- stale plant data
        if fleet_latest is not None:
            gap = (fleet_latest - latest["ts"]).total_seconds() / 60.0
            if gap > cfg["stale_plant_minutes"]:
                watch.append(f"no data for {int(gap)} min while other plants report")

        # --- soft yield conditions, require persistence
        now_flags = soft_flags(m, now, cfg, weather)
        for key, prior, prior_t, msg in (
            ("fleet_rel", prior_fr, prior_fr_t,
             f"yield {m['fleet_rel']:.2f} of fleet median" if m["fleet_rel"] is not None else ""),
            ("perf", prior_pf, prior_pf_t,
             f"energy {m['perf']:.2f} of expected so far" if m["perf"] is not None else ""),
        ):
            if not now_flags[key]:
                continue
            held = bool(prior) and pid in prior["per"] and soft_flags(
                prior["per"][pid], prior_t, cfg, prior["weather"])[key]
            if held:
                watch.append(msg)
            else:
                notes.append(msg + " (awaiting second evaluation)")
        if weather and in_window:
            notes.append("fleet-wide low output")

        if poller["data_stale"]:
            status, reasons = "UNKNOWN", ["poller data is stale; plant not judged"]
        else:
            status = "ACTION" if action else "WATCH" if watch else "OK"
            reasons = action + watch

        plants_out.append({
            "plant_id": pid,
            "name": names[pid],
            "kwp": k,
            "status": status,
            "reasons": reasons,
            "notes": notes,
            "energy_today_kwh": r(m["energy"]),
            "peak_power_kw": r(peak["power"]) if peak else None,
            "peak_time_utc": iso(peak["ts"]) if peak else None,
            "specific_yield": r(m["sy"], 3),
            "fleet_relative": r(m["fleet_rel"], 3),
            "performance_ratio_vs_expected": r(m["perf"], 3),
            "inverters": counts,
            "alarms": [{k2: v for k2, v in a.items() if k2 != "level"} for a in alarms],
            "last_good_snapshot_age_min": int((now - latest["ts"]).total_seconds() / 60),
        })

    for p in missing_cfg:
        plants_out.append({
            "plant_id": p.get("id"), "name": p["name"], "kwp": float(p["kwp"]),
            "status": "UNKNOWN" if poller["data_stale"] else ("WATCH" if series else "UNKNOWN"),
            "reasons": ["no snapshot recorded today"],
            "notes": [], "energy_today_kwh": None, "peak_power_kw": None, "peak_time_utc": None,
            "specific_yield": None, "fleet_relative": None, "performance_ratio_vs_expected": None,
            "inverters": {"running": 0, "offline": 0, "fault": 0, "null_state": 0},
            "alarms": [], "last_good_snapshot_age_min": None,
        })

    counts = {s: sum(1 for p in plants_out if p["status"] == s) for s in ("OK", "WATCH", "ACTION")}
    if poller["data_stale"]:
        fleet_status = "UNKNOWN"
    elif counts["ACTION"]:
        fleet_status = "ACTION"
    elif counts["WATCH"]:
        fleet_status = "WATCH"
    else:
        fleet_status = "OK"

    with_e = [(m["energy"], kwp.get(pid)) for pid, m in cur["per"].items()
              if m["energy"] is not None and kwp.get(pid)]
    total_energy = sum(m["energy"] for m in cur["per"].values() if m["energy"] is not None)
    total_kwp = sum(k for _, k in with_e)

    return {
        "generated_at_utc": iso(now),
        "window": {"from_utc": iso(midnight), "to_utc": iso(now)},
        "data_stale": poller["data_stale"],
        "poller": {
            "last_success_utc": poller["last_success_utc"],
            "recent_failures": poller["recent_failures"],
            "last_error_code": poller["last_error_code"],
            "stale_reason": poller["stale_reason"],
        },
        "fleet": {
            "status": fleet_status,
            "total_energy_today_kwh": r(total_energy),
            "fleet_specific_yield_kwh_per_kwp": r(sum(e for e, _ in with_e) / total_kwp, 3) if total_kwp else None,
            "median_specific_yield": r(cur["median_sy"], 3),
            "weather_suspected": bool(weather),
            "plants_ok": counts["OK"], "plants_watch": counts["WATCH"], "plants_action": counts["ACTION"],
        },
        "plants": plants_out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since-midnight", action="store_true", help="Window from 00:00 UTC (default).")
    parser.add_argument("--now", help="ISO timestamp to evaluate at (for tests).")
    parser.add_argument("--db", help="SQLite path (default: FS_DB_PATH or data/fleet.db).")
    parser.add_argument("--config", default=str(HERE / "health_config.yaml"))
    parser.add_argument("--plants", default=str(HERE / "plants.yaml"))
    parser.add_argument("--pretty", action="store_true")
    parser.add_argument("--out", help="Write the JSON atomically to this file (world-readable) "
                                      "instead of stdout.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc).replace(microsecond=0)
    cfg = load_yaml(Path(args.config))
    plants_cfg = load_yaml(Path(args.plants))

    conn = None
    try:
        conn = storage.connect_readonly(Path(args.db) if args.db else None)
        digest = build_digest(conn, now, cfg, plants_cfg)
    except sqlite3.OperationalError as exc:
        logger.error("cannot read database: %s", exc)
        digest = build_digest(None, now, cfg, plants_cfg)
        digest["poller"]["last_error_code"] = "NO_DB"
    finally:
        if conn:
            conn.close()

    # The file is read by an LLM tool that truncates long lines, so always indent it.
    text = json.dumps(digest, indent=2 if (args.pretty or args.out) else None)
    if args.out:
        out = Path(args.out)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(text + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)  # readers never see a half-written file
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
