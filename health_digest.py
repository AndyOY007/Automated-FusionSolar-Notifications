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

# Role in the project (a comment, since argparse prints the docstring as --help text). The
# decision layer of phase 2: it turns the poller's SQLite history (storage.py, opened
# read-only) into one JSON health document, applying the thresholds in health_config.yaml and
# the plant sizes in plants.yaml. It never calls the Huawei API and holds no credentials.
# Run by deploy/fusionsolar-digest.service on a timer with --out, which writes the file the
# Hermes cron job reads; heartbeat.py imports parse_ts, iso, load_yaml, load_runs and
# poller_state from here.
#
# Plant status: ACTION (needs a person), WATCH (soft concern), OK, or UNKNOWN (poller data is
# stale so nothing is judged). Hard conditions (inverter fault, all inverters offline, serious
# alarm, zero output while the fleet produces, no energy at all by the end of the day) give
# ACTION. Soft conditions (yield low against the fleet median or against the expected curve)
# give WATCH only when they held at two evaluations at least 30 minutes apart.
#
# Units and conventions: power kW, energy kWh, specific yield kWh/kWp, ratios as fractions.
# Snapshots are taken by the poller every 30 minutes on weekdays and hourly at weekends
# (scheduler.py), so "consecutive snapshots" means consecutive polls.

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

import benchmark

import yaml

import storage

logger = logging.getLogger("health_digest")

HERE = Path(__file__).parent
SEVERITY = {1: "Critical", 2: "Major", 3: "Minor", 4: "Warning"}  # alarm `lev` -> text
RANK = {"OK": 0, "WATCH": 1, "ACTION": 2}  # not referenced elsewhere in this repo


# ─────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────

def parse_ts(text: str) -> datetime:
    """Parse "YYYY-MM-DDTHH:MM:SS" with an optional trailing "Z" or fractional seconds into a
    UTC-aware datetime. Raises ValueError for any other format."""
    return datetime.strptime(text.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone.utc
    )


def iso(dt: Optional[datetime]) -> Optional[str]:
    """Format `dt` as "YYYY-MM-DDTHH:MM:SSZ" (the storage format); None stays None. No time
    zone conversion: pass UTC."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def minutes_of_day(dt: datetime) -> float:
    """Minutes since midnight of `dt`'s own clock (fractional seconds included)."""
    return dt.hour * 60 + dt.minute + dt.second / 60.0


def r(value: Optional[float], nd: int = 2) -> Optional[float]:
    """round(value, nd), keeping None as None (used for every number in the output JSON)."""
    return None if value is None else round(value, nd)


def load_yaml(path: Path) -> dict:
    """Parse a YAML file with yaml.safe_load; an empty file gives {}."""
    with open(path) as fh:
        return yaml.safe_load(fh) or {}


# ─────────────────────────────────────────────────────────────────────
# poller health
# ─────────────────────────────────────────────────────────────────────

def last_scheduled_poll(now: datetime, cfg: dict) -> tuple:
    """Most recent scheduled poll time <= now, plus the stale threshold (min)
    for that day type. Mirrors SCHEDULE_CONFIG in scheduler.py.

    Used so that staleness is measured against when a poll was last due, not against the
    clock: overnight, or on a weekend morning before polling starts, a poll from the end of the
    previous polling day is not "stale".

    Args:
        now: current time (UTC).
        cfg: the health_config.yaml dict; uses poll_schedule.weekday / .weekend, each with the
            first and last hour, the minute step and stale_minutes.

    Returns: (datetime of the last scheduled poll, stale threshold in minutes for that day).
    Looks back up to three days; if none is found, returns (now, the weekday threshold)."""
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
    """Summarise the poller's health from its recent poll_runs rows.

    Args:
        runs: poll_runs rows as dicts (ts_utc, success, error_code), newest first (load_runs).
        now: current time (UTC).
        cfg: health_config.yaml dict (consecutive_failures, poll_schedule).

    Returns: {data_stale, all_failed, stale_reason, last_success_utc, recent_failures,
    last_error_code}. data_stale is True when there was never a successful poll, the last
    success is older than the last scheduled poll minus its stale threshold, or the last
    `consecutive_failures` finished polls all failed (all_failed). last_error_code is
    "INCOMPLETE" for a failed run that never recorded a code (e.g. the poller died mid-run).
    """
    # A run row stays success=0 with no error code while the poll is still running, so such
    # a row younger than 10 minutes is skipped as "in progress" rather than counted as a failure.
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

def expected_total_kwh(kwp: float, t: datetime) -> float:
    """Expected whole-day energy in kWh: kWp x the month's kWh/kWp benchmark (benchmark.py,
    shared with daily_summary.py and report.py), for the month of `t`."""
    return kwp * benchmark.yield_per_kwp(t.month)


def expected_kwh_to(kwp: float, t: datetime, cfg: dict) -> float:
    """Half-sine daylight shape; full-day integral = kWp * the month's benchmark yield.

    Returns the energy (kWh) a healthy plant of `kwp` should have produced from the start of
    daylight until time `t`: 0 before daylight.start_hour, the full-day total from
    daylight.end_hour, and in between the integral of a half-sine power curve, which is
    (1 - cos(pi * x)) / 2 of the total at fraction x of the day."""
    h0, h1 = cfg["daylight"]["start_hour"], cfg["daylight"]["end_hour"]
    hour = minutes_of_day(t) / 60.0
    if hour <= h0:
        return 0.0
    if hour >= h1:
        return expected_total_kwh(kwp, t)
    frac = (1 - math.cos(math.pi * (hour - h0) / (h1 - h0))) / 2
    return expected_total_kwh(kwp, t) * frac


def integrate_kwh(rows: list) -> Optional[float]:
    """Energy in kWh from a plant's power readings (kW) by the trapezoid rule.

    Args:
        rows: series entries with "ts" (datetime) and "power" (kW or None), oldest first.

    Returns None with fewer than two readings. A gap longer than two hours between neighbours
    is not bridged (contributes nothing), so an outage is not filled with invented energy."""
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
    """A plant's energy so far today in kWh: the API's own day_energy counter if it looks
    trustworthy, otherwise integrated from power.

    The counter is used when its latest value is within 0.5 kWh of its maximum today. A lower
    latest value means it reset (or went backwards) mid-day, so the power is integrated
    instead. None if neither source has data."""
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
    """The 50 most recent poll_runs rows at or before `now`, newest first, as plain dicts
    (id, ts_utc, success, error_code)."""
    cur = conn.execute(
        "SELECT id, ts_utc, success, error_code FROM poll_runs "
        "WHERE ts_utc <= ? ORDER BY ts_utc DESC, id DESC LIMIT 50", (iso(now),)
    )
    return [dict(row) for row in cur]


def load_series(conn: sqlite3.Connection, midnight: datetime, now: datetime) -> dict:
    """Today's readings per plant, from successful polls only.

    Returns: {plant_id: [entry, ...]} with entries oldest first, each {ts (datetime), name,
    power (kW, the plant's PV power), day_energy (kWh counter), grid (kW, negative = importing),
    inverters (list of the stored inverter dicts), alarms (list of the stored alarm dicts)}.
    A plant with no successful snapshot in the window is absent."""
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
    """Installed kWp of a plant from plants.yaml: matched by id first, then by case-insensitive
    name. None if the plant is not configured (its yield checks are then skipped)."""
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
    """Yield metrics for every plant as they stood at time `t`, using only readings up to `t`.

    Called for "now" and again for the earlier time that soft conditions must also have held.

    Returns: {per: {plant_id: {energy kWh, sy (specific yield kWh/kWp), perf (energy divided
    by the expected curve so far), fleet_rel (sy / fleet median sy)}}, median_sy, fleet_perf
    (median perf, needs two plants), weather (fleet_perf below weather_fleet_ratio, i.e. the
    whole fleet is low and the cause is probably cloud)}. Any value may be None.
    """
    per: dict = {}
    for pid, rows in series.items():
        upto = [x for x in rows if x["ts"] <= t]
        energy = energy_today(upto) if upto else None
        k = kwp.get(pid)
        sy = energy / k if (energy is not None and k) else None
        per[pid] = {"energy": energy, "sy": sy, "perf": None, "fleet_rel": None}

    # Reference yield: median specific yield across plants. Plants at zero are left out (the
    # truthiness test), so offline plants do not drag the reference down.
    ys = [m["sy"] for m in per.values() if m["sy"]]
    median_sy = statistics.median(ys) if ys else None
    # perf (actual vs expected so far) is computed from 09:00 on; this 9 is hard-coded here,
    # while whether it is judged is governed by perf_ratio_after_hour in soft_flags().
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
    """Which soft yield conditions hold for one plant's metrics at time t.

    Args:
        m: one plant's entry from metrics_at()["per"].
        t: evaluation time; both conditions need t inside eval_window (inclusive).
        cfg: health_config.yaml dict.
        weather: True if the whole fleet is low, which suppresses the "perf" condition.

    Returns: {"fleet_rel": bool, "perf": bool}. fleet_rel: yield below fleet_relative_watch of
    the fleet median, judged from fleet_relative_after_hour. perf: energy below
    perf_ratio_watch of the expected curve, judged from perf_ratio_after_hour."""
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
    count as a separate evaluation.

    This is what makes soft conditions need persistence: now is compared with the evaluation
    `persistence_minutes` earlier, but never before `after_hour` today, and only if that is at
    least 30 minutes ago."""
    prior = now - timedelta(minutes=cfg["persistence_minutes"])
    earliest = now.replace(hour=after_hour, minute=0, second=0, microsecond=0)
    if prior < earliest:
        prior = earliest
    return prior if (now - prior) >= timedelta(minutes=30) else None


# ─────────────────────────────────────────────────────────────────────
# inverters and alarms
# ─────────────────────────────────────────────────────────────────────

def classify_inverter(inv: dict, cfg: dict) -> str:
    """Classify one stored inverter dict as "fault", "offline", "null_state" or "running".

    fault: state code in fault_state_codes. offline: reported offline, or state code in
    offline_state_codes. null_state: neither a state code nor an online flag was reported.
    Anything else is "running". The standby state codes (0-3 and 40960) are in neither code
    list, so a standby inverter that is not also reported offline counts as running, not as a
    fault or an outage."""
    code, online = inv.get("state_code"), inv.get("online")
    if code in cfg["fault_state_codes"]:
        return "fault"
    if online is False or code in cfg["offline_state_codes"]:
        return "offline"
    if code is None and online is None:
        return "null_state"
    return "running"


def summarise_alarms(raw_alarms: list) -> list:
    """Reduce stored alarm dicts to [{name, severity (text), level (int or None), since (ISO
    UTC from the alarm's raiseTime in epoch ms, or None)}]. An unknown `lev` keeps its raw
    value as the severity text."""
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
    """Evaluate the whole fleet at `now` and return the digest dict (the JSON document).

    Args:
        conn: read-only connection to fleet.db, or None when the database is missing (the
            poller is then reported as having no successful poll).
        now: evaluation time (UTC); the window is midnight UTC to now.
        cfg: health_config.yaml dict; plants_cfg: plants.yaml dict.

    Returns: {generated_at_utc, window, data_stale, poller, fleet {status, totals, counts},
    plants [per-plant dicts with status, reasons, notes, energy, peak, inverter counts,
    alarms]}. A plant's "reasons" are the ACTION then WATCH strings that decided its status;
    "notes" are observations that do not change it. Pure apart from reading the database.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    runs = load_runs(conn, now) if conn else []
    poller = poller_state(runs, now, cfg)
    series = load_series(conn, midnight, now) if conn else {}

    # Stage 1 -- plant names and kWp, and configured plants with no snapshot today.
    names = {pid: rows[-1]["name"] for pid, rows in series.items()}
    kwp = {pid: match_kwp(pid, names[pid], plants_cfg) for pid in series}
    # configured plants that never appeared today (matched by name only)
    seen_names = {n.strip().lower() for n in names.values()}
    missing_cfg = [
        p for p in plants_cfg.get("plants", [])
        if p.get("id") not in series and p.get("name", "").strip().lower() not in seen_names
    ]

    # Stage 2 -- fleet-level context: metrics now, whether we are inside the evaluation window,
    # the metrics at the earlier evaluation time for each soft condition, and whether the
    # fleet is producing at all right now (median of latest power per kWp).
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

    # Stage 3 -- judge each plant. Conditions that add to `action` are hard (-> ACTION);
    # those that add to `watch` are soft (-> WATCH); `notes` never change the status.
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

        # --- peak (highest recorded power today, for the narrative only)
        powered = [x for x in rows if x["power"] is not None]
        peak = max(powered, key=lambda x: x["power"]) if powered else None

        # --- inverters (latest snapshot): a fault is always ACTION; the offline checks apply only
        # inside the evaluation window, because inverters sleep outside it. All offline = ACTION,
        # some offline = WATCH.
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

        # --- alarms (latest snapshot): Critical/Major -> ACTION, Minor -> WATCH, Warning is listed
        # in the output but does not affect status.
        alarms = summarise_alarms(latest["alarms"])
        crit = [a for a in alarms if a["level"] in (1, 2)]
        minor = [a for a in alarms if a["level"] == 3]
        if crit:
            action.append("active {} alarm: {}".format(
                crit[0]["severity"].lower(), "; ".join(sorted({str(a["name"]) for a in crit}))))
        if minor:
            watch.append("active minor alarm: {}".format("; ".join(sorted({str(a["name"]) for a in minor}))))

        # --- zero output while the fleet produces: the last `zero_consecutive` snapshots are all
        # at or below zero_power_frac_of_kwp x kWp (0.05 kW if the kWp is unknown), all inside
        # the evaluation window.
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

        # --- stale plant data: this plant's latest snapshot is much older than the fleet's latest
        if fleet_latest is not None:
            gap = (fleet_latest - latest["ts"]).total_seconds() / 60.0
            if gap > cfg["stale_plant_minutes"]:
                watch.append(f"no data for {int(gap)} min while other plants report")

        # --- soft yield conditions, require persistence: a condition holding now becomes WATCH
        # only if it also held at the earlier evaluation; otherwise it is a note
        # "(awaiting second evaluation)".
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

        # Final status. If the poller itself is stale, none of the above can be trusted.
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

    # Stage 4 -- configured plants that produced no snapshot today are listed too.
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

    # Stage 5 -- fleet totals. The fleet status is the worst plant status (UNKNOWN when the
    # poller is stale). Fleet specific yield counts only plants with a known kWp.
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
    """Build the digest for `now` and print it, or write it to --out.

    Returns 0 even when plants are unhealthy. --since-midnight is accepted but has no effect
    (the window is always from 00:00 UTC). A missing or unreadable database (sqlite3
    OperationalError) produces a digest with an unavailable poller and last_error_code NO_DB
    instead of failing; other errors, such as a bad config file, propagate. With --out the
    file is written indented, to a temporary file first and then renamed over the target, and is
    made world-readable (mode 644) so the separate Hermes user can read it."""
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
