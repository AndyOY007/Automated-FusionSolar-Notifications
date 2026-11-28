#!/usr/bin/env python3
"""
report.py -- historical performance report for ONE FusionSolar plant.

Pulls daily plant KPIs, per-inverter daily yield and active alarms for a date
range, then writes three files to ./reports/:

    <plant>_<from>_<to>_raw.json      untouched API responses (audit trail)
    <plant>_<from>_<to>_summary.json  computed metrics (feed to LLM / docs)
    <plant>_<from>_<to>.md            human-readable report

Usage (run from the repo dir on tsl-server so it shares .env + token cache; the file is
report.py, the commands below say generate_report.py from before it was renamed):
    python generate_report.py --list-plants
    python generate_report.py --station NE=12345678 --from 2026-09-01 --to 2026-09-28
    python generate_report.py --plant-name <name-fragment> --from 2026-08-01 --to 2026-08-31

API call budget per run (single plant, range within one month):
    /thirdData/stations ........ 1
    /thirdData/getKpiStationDay  1 per calendar month touched
    /thirdData/getDevList ...... 1
    /thirdData/getDevKpiDay .... 1 per month per inverter devTypeId (1 / 38)
    /thirdData/getAlarmList .... 1
  => typically 5 calls. Historical-KPI endpoints have tighter per-account flow
  limits than the real-time ones and share quota with scheduler.py, so avoid
  running this right on top of a scheduled poll. A 407 on any section is
  caught and reported as "unavailable" instead of aborting the whole report.

Metric definitions (so numbers can be defended):
    Specific yield Yf  = E_AC [kWh] / P_STC [kWp]                   (kWh/kWp)
    Expected yield     = P_STC x the month's kWh/kWp benchmark (benchmark.py; same basis as
                         daily_summary.py -- a design-expectation ratio, NOT
                         an IEC 61724 PR)
    PR (IEC 61724)     = Yf / Yr, Yr = H_POA [kWh/m2] / 1 kW/m2. Only computed
                         when the plant reports radiation_intensity (i.e. has
                         an EMI / irradiance sensor). Otherwise shown as n/a.
    Self-consumption   = (E_PV - E_export) / E_PV
    Self-sufficiency   = (E_load - E_import) / E_load   (needs metered load)
    Availability proxy = days with yield >= 10% of expected / days in range.
                         Proxy only -- true availability needs 5-min device
                         state history, which the NBI doesn't expose cheaply.

Role in the project: a manual, operator-run reporting tool, separate from the polling and
Telegram path. It talks to the Huawei API directly (login or cached token, plant list, and
the history endpoints getKpiStationDay and getDevKpiDay, which client.py has no wrapper for,
so they go through the client's private _post). It does not read or write fleet.db.
Credentials come from the environment / .env only. The files it writes under ./reports/
contain plant names, addresses and device serial numbers (the raw file holds the full API
responses); that folder is not in .gitignore.

Units: energies kWh, capacity kWp, irradiation kWh/m2, ratios as fractions (0.8 = 80 %).
Dates are plant-local calendar days (see --tz-offset).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import benchmark
from client import (
    ALARM_SEVERITY_DESCRIPTIONS,
    FusionSolarAPIError,
    build_client_from_env,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("generate_report")

# Expected yield per kWp comes from the per-month table in benchmark.py (shared with
# daily_summary.py and health_digest.py).

INVERTER_DEV_TYPES = (1, 38)  # String Inverter, Residential Inverter
CALL_SPACING_S = 3.0          # gap between NBI calls to stay polite on quota
UNDERPERFORM_THRESHOLD = -0.10  # inverter Yf >10% below plant median -> flag
LOW_DAY_FRACTION = 0.10       # day counts as "down" below 10% of expected

# dataItemMap keys differ between NBI versions / plant types. First non-null
# key in each list wins. Output field -> candidate API keys, for getKpiStationDay rows:
# pv_kwh = inverter AC energy, export/import/load/self_use = grid and site flows,
# irradiation_kwh_m2 = plant "radiation_intensity" (used as H_POA in kWh/m2 for the PR),
# platform_pr/theory_kwh = values the platform computes (read but not used below),
# charge/discharge = battery throughput.
STATION_DAY_KEYS: dict[str, list[str]] = {
    "pv_kwh":          ["inverter_power", "PVYield", "inverterYield"],
    "export_kwh":      ["ongrid_power"],
    "import_kwh":      ["buyPower", "buy_power"],
    "load_kwh":        ["use_power"],
    "self_use_kwh":    ["selfUsePower", "self_use_power"],
    "irradiation_kwh_m2": ["radiation_intensity"],
    "theory_kwh":      ["theory_power"],
    "platform_pr":     ["performance_ratio"],
    "charge_kwh":      ["chargeCap"],
    "discharge_kwh":   ["dischargeCap"],
}
# Same idea for getDevKpiDay rows: one inverter's daily yield and its installed kWp.
DEV_DAY_KEYS: dict[str, list[str]] = {
    "yield_kwh":    ["product_power"],
    "capacity_kwp": ["installed_capacity"],
}


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def load_dotenv_if_present() -> None:
    """Load KEY=VALUE lines from the .env file beside this script into os.environ (real
    environment variables win; blanks, # lines and surrounding quotes handled; missing file
    is fine)."""
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _f(v: Any) -> Optional[float]:
    """float(v), or None for None, "", "N/A" or anything non-numeric."""
    try:
        if v is None or v == "" or v == "N/A":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _pick(dim: dict, keys: list[str]) -> Optional[float]:
    """The first of `keys` present in `dim` with a numeric value (see STATION_DAY_KEYS), else None."""
    for k in keys:
        val = _f(dim.get(k))
        if val is not None:
            return val
    return None


def _month_starts(d_from: date, d_to: date) -> list[date]:
    """First day of every calendar month touched by d_from..d_to. The history endpoints return
    one month per call, so this is the list of calls to make."""
    out, cur = [], d_from.replace(day=1)
    while cur <= d_to:
        out.append(cur)
        cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def _ms(d: date, tz: timezone) -> int:
    """Midday of the given date in plant-local time, as epoch ms. Midday avoids
    any off-by-one if the platform bucketing differs from our tz assumption."""
    return int(datetime(d.year, d.month, d.day, 12, tzinfo=tz).timestamp() * 1000)


def _to_local_date(ms: Any, tz: timezone) -> Optional[date]:
    v = _f(ms)
    if v is None:
        return None
    return datetime.fromtimestamp(v / 1000, tz=tz).date()


def _slug(s: str) -> str:
    """File-name-safe version of a plant name: runs of non-alphanumerics become "_", at most
    50 characters, "plant" if nothing is left."""
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")[:50] or "plant"


def _pct(x: Optional[float]) -> str:
    """Fraction as a percent string with one decimal ("n/a" for None)."""
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _num(x: Optional[float], nd: int = 1) -> str:
    """Number with thousands separators and `nd` decimals ("n/a" for None)."""
    return "n/a" if x is None else f"{x:,.{nd}f}"


def _sum(values: list[Optional[float]]) -> Optional[float]:
    """Sum of the non-None values rounded to 3 decimals; None if there are none (so "no data"
    stays distinct from 0)."""
    vals = [v for v in values if v is not None]
    return round(sum(vals), 3) if vals else None


# ----------------------------------------------------------------------------
# Data pulls (use the client's _post so 305 re-login / 407 backoff and the
# shared token cache all behave exactly as in scheduler.py)
# ----------------------------------------------------------------------------

class Puller:
    """Makes the report's API calls and records them.

    Attributes:
        raw: {label: {path, payload, response | error}} for every call, written out as the
            *_raw.json audit trail.
        errors: {label: "failCode=... message"} for calls that failed; the report is still
            produced and marks those sections unavailable.
    """

    def __init__(self, client):
        self.client = client
        self.raw: dict[str, Any] = {}
        self.errors: dict[str, str] = {}
        self._last_call = 0.0

    def _call(self, label: str, path: str, payload: dict) -> Optional[dict]:
        """POST via the client's _post (so token reuse, the 305 re-login and the 407/429 backoff
        apply), at least CALL_SPACING_S after the previous call. Returns the response body, or
        None after recording a FusionSolarAPIError in `errors` (other exceptions, such as
        network errors, propagate)."""
        gap = time.time() - self._last_call
        if gap < CALL_SPACING_S:
            time.sleep(CALL_SPACING_S - gap)
        try:
            body = self.client._post(path, payload)
            self.raw[label] = {"path": path, "payload": payload, "response": body}
            return body
        except FusionSolarAPIError as exc:
            msg = f"failCode={exc.fail_code} {exc.message or ''}".strip()
            logger.error("%s failed: %s", label, msg)
            self.errors[label] = msg
            self.raw[label] = {"path": path, "payload": payload, "error": exc.raw}
            return None
        finally:
            self._last_call = time.time()


def pull_station_days(p: Puller, code: str, d_from: date, d_to: date, tz: timezone) -> list[dict]:
    """Daily plant KPIs for d_from..d_to from getKpiStationDay, one call per calendar month.

    Returns one dict per day that the API returned, sorted by date: "date" (ISO) plus every
    STATION_DAY_KEYS field (None when absent). Days the API did not return are simply missing
    from the list; a failed month contributes no rows."""
    days: dict[date, dict] = {}
    for m in _month_starts(d_from, d_to):
        body = p._call(
            f"getKpiStationDay_{m:%Y-%m}",
            "/thirdData/getKpiStationDay",
            {"stationCodes": code, "collectTime": _ms(m, tz)},
        )
        for item in (body or {}).get("data") or []:
            d = _to_local_date(item.get("collectTime"), tz)
            if d is None or not (d_from <= d <= d_to):
                continue
            dim = item.get("dataItemMap") or {}
            row = {k: _pick(dim, keys) for k, keys in STATION_DAY_KEYS.items()}
            row["date"] = d.isoformat()
            days[d] = row
    return [days[k] for k in sorted(days)]


def pull_inverters(p: Puller, code: str) -> list[dict]:
    """The plant's inverters (device types in INVERTER_DEV_TYPES) from getDevList, as
    {id, name, sn, devTypeId, model}."""
    body = p._call("getDevList", "/thirdData/getDevList", {"stationCodes": code})
    devs = []
    for d in (body or {}).get("data") or []:
        if d.get("devTypeId") in INVERTER_DEV_TYPES:
            devs.append({
                "id": d.get("id"),
                "name": d.get("devName") or str(d.get("id")),
                "sn": d.get("esnCode"),
                "devTypeId": d.get("devTypeId"),
                "model": d.get("model") or d.get("invType"),
            })
    return devs


def pull_inverter_days(p: Puller, invs: list[dict], d_from: date, d_to: date, tz: timezone) -> dict:
    """Returns {dev_id: {"days": {iso: kWh}, "capacity_kwp": float|None}}.

    One getDevKpiDay call per device type, per chunk of 100 devices, per calendar month.
    capacity_kwp is the last non-zero installed_capacity seen for the device."""
    out: dict[Any, dict] = {i["id"]: {"days": {}, "capacity_kwp": None} for i in invs}
    by_type: dict[int, list] = {}
    for i in invs:
        by_type.setdefault(i["devTypeId"], []).append(i["id"])

    for dev_type, ids in by_type.items():
        for chunk_start in range(0, len(ids), 100):
            chunk = ids[chunk_start:chunk_start + 100]
            for m in _month_starts(d_from, d_to):
                body = p._call(
                    f"getDevKpiDay_{dev_type}_{m:%Y-%m}_{chunk_start}",
                    "/thirdData/getDevKpiDay",
                    {
                        "devIds": ",".join(str(x) for x in chunk),
                        "devTypeId": dev_type,
                        "collectTime": _ms(m, tz),
                    },
                )
                for item in (body or {}).get("data") or []:
                    dev_id = item.get("devId")
                    # devId comes back as int or str depending on version
                    key = next((k for k in out if str(k) == str(dev_id)), None)
                    if key is None:
                        continue
                    d = _to_local_date(item.get("collectTime"), tz)
                    if d is None or not (d_from <= d <= d_to):
                        continue
                    dim = item.get("dataItemMap") or {}
                    y = _pick(dim, DEV_DAY_KEYS["yield_kwh"])
                    cap = _pick(dim, DEV_DAY_KEYS["capacity_kwp"])
                    if y is not None:
                        out[key]["days"][d.isoformat()] = y
                    if cap:
                        out[key]["capacity_kwp"] = cap
    return out


def pull_alarms(p: Puller, code: str, d_from: date, d_to: date, tz: timezone) -> list[dict]:
    """Alarms for the plant between the start of d_from and the end of d_to (capped at now),
    from getAlarmList, as {name, device, severity, raised, cause, repair}.

    Unlike client.py, this does not filter on the alarm `status` field, so everything the
    endpoint returns for the window is listed."""
    begin = int(datetime(d_from.year, d_from.month, d_from.day, tzinfo=tz).timestamp() * 1000)
    end_day = d_to + timedelta(days=1)
    end = min(
        int(datetime(end_day.year, end_day.month, end_day.day, tzinfo=tz).timestamp() * 1000),
        int(time.time() * 1000),
    )
    body = p._call(
        "getAlarmList",
        "/thirdData/getAlarmList",
        {"stationCodes": code, "beginTime": begin, "endTime": end, "language": "en_US"},
    )
    alarms = []
    for a in (body or {}).get("data") or []:
        raised = _f(a.get("raiseTime"))
        alarms.append({
            "name": a.get("alarmName"),
            "device": a.get("devName"),
            "severity": ALARM_SEVERITY_DESCRIPTIONS.get(a.get("lev"), str(a.get("lev"))),
            "raised": datetime.fromtimestamp(raised / 1000, tz=tz).isoformat() if raised else None,
            "cause": a.get("alarmCause"),
            "repair": a.get("repairSuggestion"),
        })
    return alarms


# ----------------------------------------------------------------------------
# Analysis
# ----------------------------------------------------------------------------

def analyse(plant: dict, days: list[dict], invs: list[dict], inv_days: dict,
            alarms: list[dict], d_from: date, d_to: date) -> dict:
    """Compute every metric in the module docstring from the pulled data.

    Args:
        plant: the plant-list row (capacity, name, code, address, grid connection date).
        days, invs, inv_days, alarms: outputs of the pull_* functions above.
        d_from, d_to: inclusive report range.

    Returns:
        The summary dict written to *_summary.json: plant, period, assumptions, totals, kpis,
        data_quality, worst_days, best_days, inverters, alarms and daily. Values are None when
        their inputs are missing. Side effect: it adds import_derived, specific_yield,
        vs_expected and pr_iec to the dicts in `days` in place, and the same dicts become
        summary["daily"].
    """
    cap = _f(plant.get("capacity"))
    n_days = (d_to - d_from).days + 1
    def exp_for(day_iso: str) -> Optional[float]:
        """Expected kWh for one day: capacity x that day's month benchmark (None w/o capacity)."""
        return cap * benchmark.yield_per_kwp(int(day_iso[5:7])) if cap else None

    # Expected per day, one value per calendar day of the range (the benchmark varies by month).
    exp_days = [exp_for((d_from + timedelta(days=i)).isoformat()) for i in range(n_days)]
    exp_day = sum(exp_days) / n_days if cap and n_days else None   # period average, for display

    charge = _sum([d["charge_kwh"] for d in days])
    discharge = _sum([d["discharge_kwh"] for d in days])

    # Stage 1 -- per-day derived fields. With no battery throughput and no import figure from
    # the API, import is derived as load - pv + export (floored at 0).
    has_battery = bool(charge or discharge)
    for d in days:
        # Per-day import derivation, same rule as the totals below
        d["import_derived"] = False
        if (d["import_kwh"] is None and not has_battery and None not in
                (d["load_kwh"], d["pv_kwh"], d["export_kwh"])):
            d["import_kwh"] = max(0.0, round(d["load_kwh"] - d["pv_kwh"] + d["export_kwh"], 3))
            d["import_derived"] = True
        d["specific_yield"] = round(d["pv_kwh"] / cap, 3) if (cap and d["pv_kwh"] is not None) else None
        d_exp = exp_for(d["date"])
        d["vs_expected"] = round(d["pv_kwh"] / d_exp, 3) if (d_exp and d["pv_kwh"] is not None) else None
        if cap and d["pv_kwh"] is not None and d["irradiation_kwh_m2"]:
            d["pr_iec"] = round((d["pv_kwh"] / cap) / d["irradiation_kwh_m2"], 3)
        else:
            d["pr_iec"] = None

    # Stage 2 -- period totals and day counts.
    pv = _sum([d["pv_kwh"] for d in days])
    export = _sum([d["export_kwh"] for d in days])
    imp = _sum([d["import_kwh"] for d in days])
    load = _sum([d["load_kwh"] for d in days])
    irr = _sum([d["irradiation_kwh_m2"] for d in days])
    import_derived = any(d["import_derived"] for d in days)

    days_with_data = [d for d in days if d["pv_kwh"] is not None]
    missing_days = n_days - len(days_with_data)
    low_days = [d["date"] for d in days_with_data
                if exp_for(d["date"]) and d["pv_kwh"] < LOW_DAY_FRACTION * exp_for(d["date"])]
    ranked = sorted([d for d in days_with_data if d["specific_yield"] is not None],
                    key=lambda d: d["specific_yield"])

    yf_total = pv / cap if (pv is not None and cap) else None
    expected_total = sum(exp_days) if cap else None

    # PR only over days that have irradiance, else it's biased
    pr_days = [d for d in days_with_data if d["irradiation_kwh_m2"]]
    pr_iec = None
    if cap and pr_days:
        e = sum(d["pv_kwh"] for d in pr_days)
        h = sum(d["irradiation_kwh_m2"] for d in pr_days)
        pr_iec = round((e / cap) / h, 3) if h else None

    # Energy flows. Import is derived per day above only when the API gives
    # none AND no battery throughput is reported: on hybrid sites the naive
    # load - pv + export balance overstates import by net battery discharge.

    # Self-consumption = share of PV not exported; self-sufficiency = share of load not
    # imported. Each is None if its inputs are missing (self-sufficiency needs a metered load).
    self_cons = (pv - export) / pv if (pv and export is not None) else None
    self_suff = (load - imp) / load if (load and imp is not None) else None

    # Stage 3 -- per-inverter specific yield, and the deviation of each from the plant's median
    # inverter; below UNDERPERFORM_THRESHOLD sets the "flag". Needs at least one inverter with
    # both yield and capacity.
    inv_rows = []
    for i in invs:
        rec = inv_days.get(i["id"]) or {}
        e = _sum(list(rec.get("days", {}).values()))
        c = rec.get("capacity_kwp")
        inv_rows.append({
            **i,
            "yield_kwh": e,
            "capacity_kwp": c,
            "specific_yield": round(e / c, 3) if (e is not None and c) else None,
            "days_reported": len(rec.get("days", {})),
        })
    yfs = [r["specific_yield"] for r in inv_rows if r["specific_yield"] is not None]
    median_yf = statistics.median(yfs) if yfs else None
    for r in inv_rows:
        if median_yf and r["specific_yield"] is not None:
            r["dev_from_median"] = round(r["specific_yield"] / median_yf - 1, 3)
            r["flag"] = r["dev_from_median"] < UNDERPERFORM_THRESHOLD
        else:
            r["dev_from_median"], r["flag"] = None, False
    inv_sum = _sum([r["yield_kwh"] for r in inv_rows])

    # Stage 4 -- alarm counts by severity, then assemble the summary. "availability_proxy" =
    # (days with data - days below LOW_DAY_FRACTION of expected) / days in the range, so days
    # with no data also count against it.
    sev_counts: dict[str, int] = {}
    for a in alarms:
        sev_counts[a["severity"]] = sev_counts.get(a["severity"], 0) + 1

    return {
        "plant": {
            "name": plant.get("plantName"),
            "code": plant.get("plantCode"),
            "capacity_kwp": cap,
            "address": plant.get("plantAddress"),
            "grid_connection_date": plant.get("gridConnectionDate"),
        },
        "period": {"from": d_from.isoformat(), "to": d_to.isoformat(), "days": n_days},
        "assumptions": {
            "expected_yield_kwh_per_kwp": {
                f"{m:02d}": benchmark.yield_per_kwp(m)
                for m in sorted({(d_from + timedelta(days=i)).month for i in range(n_days)})
            },
            "expected_kwh_per_day": round(exp_day, 2) if exp_day else None,
            "low_day_threshold_fraction": LOW_DAY_FRACTION,
            "underperform_threshold": UNDERPERFORM_THRESHOLD,
        },
        "totals": {
            "pv_kwh": pv, "export_kwh": export, "import_kwh": imp,
            "import_derived_from_balance": import_derived,
            "load_kwh": load, "battery_charge_kwh": charge, "battery_discharge_kwh": discharge,
            "irradiation_kwh_m2": irr,
            "expected_kwh": round(expected_total, 1) if expected_total else None,
        },
        "kpis": {
            "specific_yield_kwh_kwp": round(yf_total, 2) if yf_total else None,
            "avg_daily_specific_yield": round(yf_total / len(days_with_data), 2)
                if (yf_total and days_with_data) else None,
            "yield_vs_expected": round(pv / expected_total, 3) if (pv and expected_total) else None,
            "pr_iec61724": pr_iec,
            "pr_days_with_irradiance": len(pr_days),
            "self_consumption": round(self_cons, 3) if self_cons is not None else None,
            "self_sufficiency": round(self_suff, 3) if self_suff is not None else None,
            "availability_proxy": round((len(days_with_data) - len(low_days)) / n_days, 3),
        },
        "data_quality": {
            "days_missing": missing_days,
            "low_yield_days": low_days,
            "inverter_sum_vs_plant": round(inv_sum / pv, 3) if (inv_sum and pv) else None,
        },
        "worst_days": ranked[:3],
        "best_days": ranked[-3:][::-1],
        "inverters": inv_rows,
        "alarms": {"count_by_severity": sev_counts, "items": alarms},
        "daily": days,
    }


# ----------------------------------------------------------------------------
# Markdown
# ----------------------------------------------------------------------------

def render_md(s: dict, errors: dict) -> str:
    """Render the analyse() summary as the markdown report.

    Args:
        s: the summary dict from analyse().
        errors: Puller.errors; failed sections are named in the Data quality list, and an
            alarm-call failure replaces the alarm section with a notice.

    Returns: the markdown text (at most 15 alarms are listed)."""
    p, t, k, dq, a = s["plant"], s["totals"], s["kpis"], s["data_quality"], s["assumptions"]
    L: list[str] = []
    L.append(f"# {p['name']} — Performance Report")
    L.append(f"**Period:** {s['period']['from']} to {s['period']['to']} ({s['period']['days']} days)  ")
    L.append(f"**Plant code:** {p['code']}  ")
    L.append(f"**Installed capacity:** {_num(p['capacity_kwp'], 2)} kWp")
    L.append("")
    L.append("## Summary")
    L.append("| Metric | Value |")
    L.append("|---|---|")
    L.append(f"| PV energy (AC) | {_num(t['pv_kwh'])} kWh |")
    L.append(f"| Expected (monthly benchmark, avg {_num(a['expected_kwh_per_day'])} kWh/day) | {_num(t['expected_kwh'])} kWh |")
    L.append(f"| Yield vs expected | {_pct(k['yield_vs_expected'])} |")
    L.append(f"| Specific yield (period) | {_num(k['specific_yield_kwh_kwp'], 2)} kWh/kWp |")
    L.append(f"| Avg daily specific yield | {_num(k['avg_daily_specific_yield'], 2)} kWh/kWp/day |")
    pr_note = f" ({k['pr_days_with_irradiance']} days with irradiance)" if k["pr_iec61724"] else " (no irradiance sensor data)"
    L.append(f"| PR (IEC 61724) | {_pct(k['pr_iec61724'])}{pr_note} |")
    L.append(f"| Grid export | {_num(t['export_kwh'])} kWh |")
    imp_note = " (derived from energy balance)" if t["import_derived_from_balance"] else ""
    L.append(f"| Grid import | {_num(t['import_kwh'])} kWh{imp_note} |")
    L.append(f"| Site consumption | {_num(t['load_kwh'])} kWh |")
    if t["battery_charge_kwh"] or t["battery_discharge_kwh"]:
        L.append(f"| Battery charge / discharge | {_num(t['battery_charge_kwh'])} / {_num(t['battery_discharge_kwh'])} kWh |")
    L.append(f"| Self-consumption | {_pct(k['self_consumption'])} |")
    L.append(f"| Self-sufficiency | {_pct(k['self_sufficiency'])} |")
    L.append(f"| Availability (proxy) | {_pct(k['availability_proxy'])} |")
    L.append("")

    if s["inverters"]:
        L.append("## Inverters")
        L.append("| Inverter | SN | kWh | kWp | kWh/kWp | vs median | Flag |")
        L.append("|---|---|---|---|---|---|---|")
        for r in s["inverters"]:
            dev = "n/a" if r["dev_from_median"] is None else f"{r['dev_from_median'] * 100:+.1f}%"
            L.append(f"| {r['name']} | {r['sn'] or ''} | {_num(r['yield_kwh'])} | "
                     f"{_num(r['capacity_kwp'], 2)} | {_num(r['specific_yield'], 2)} | {dev} | "
                     f"{'⚠ underperforming' if r['flag'] else ''} |")
        L.append("")

    if s["worst_days"]:
        L.append("## Lowest-yield days")
        for d in s["worst_days"]:
            L.append(f"- {d['date']}: {_num(d['pv_kwh'])} kWh "
                     f"({_num(d['specific_yield'], 2)} kWh/kWp, {_pct(d['vs_expected'])} of expected)")
        L.append("")

    L.append("## Alarms (active in period)")
    if "getAlarmList" in errors:
        L.append("Alarm data unavailable for this run (see Data quality).")
    elif s["alarms"]["items"]:
        L.append(", ".join(f"{sev}: {n}" for sev, n in s["alarms"]["count_by_severity"].items()))
        L.append("")
        for al in s["alarms"]["items"][:15]:
            L.append(f"- [{al['severity']}] {al['name']} — {al['device']} (raised {al['raised']})")
    else:
        L.append("No active alarms returned for the period.")
    L.append("")

    L.append("## Data quality")
    L.append(f"- Days with no plant data: {dq['days_missing']}")
    L.append(f"- Days below {int(a['low_day_threshold_fraction'] * 100)}% of expected: "
             f"{', '.join(dq['low_yield_days']) or 'none'}")
    if dq["inverter_sum_vs_plant"] is not None:
        L.append(f"- Σ inverter yield / plant yield: {_pct(dq['inverter_sum_vs_plant'])}")
    for label, msg in errors.items():
        L.append(f"- ⚠ `{label}` unavailable: {msg}")
    L.append("")
    L.append("## Daily data")
    L.append("| Date | PV kWh | kWh/kWp | vs exp | Export | Import | Load |")
    L.append("|---|---|---|---|---|---|---|")
    for d in s["daily"]:
        L.append(f"| {d['date']} | {_num(d['pv_kwh'])} | {_num(d['specific_yield'], 2)} | "
                 f"{_pct(d['vs_expected'])} | {_num(d['export_kwh'])} | "
                 f"{_num(d['import_kwh'])} | {_num(d['load_kwh'])} |")
    L.append("")
    return "\n".join(L)


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def main() -> int:
    """CLI entry point: pick one plant, pull its history, analyse it, write three files.

    Returns: 0 on success; 1 if the report was written but some sections failed (partial);
    2 if the plant list failed or the plant selection did not match exactly one plant.
    build_client_from_env() is not wrapped, so missing FUSIONSOLAR_* variables raise KeyError
    with a traceback.
    """
    ap = argparse.ArgumentParser(description="FusionSolar single-plant performance report")
    ap.add_argument("--station", help="plantCode, e.g. NE=12345678")
    ap.add_argument("--plant-name", help="case-insensitive substring match on plantName")
    ap.add_argument("--from", dest="d_from", help="YYYY-MM-DD (inclusive)")
    ap.add_argument("--to", dest="d_to", help="YYYY-MM-DD (inclusive), default yesterday")
    ap.add_argument("--tz-offset", type=float, default=0.0,
                    help="plant UTC offset in hours (Ghana = 0)")
    ap.add_argument("--out", default="reports", help="output directory")
    ap.add_argument("--list-plants", action="store_true")
    ap.add_argument("--skip-inverters", action="store_true",
                    help="skip per-inverter pull (saves quota)")
    args = ap.parse_args()

    load_dotenv_if_present()
    # The plant's calendar days are bucketed with a fixed UTC offset (default 0 = Ghana).
    tz = timezone(timedelta(hours=args.tz_offset))
    client = build_client_from_env()
    p = Puller(client)

    try:
        plants = client.get_all_plants()
    except FusionSolarAPIError as exc:
        logger.error("Could not fetch plant list: failCode=%s %s", exc.fail_code, exc.message)
        return 2

    if args.list_plants:
        for pl in plants:
            print(f"{pl.get('plantCode'):<20} {_num(_f(pl.get('capacity')), 2):>8} kWp  {pl.get('plantName')}")
        return 0

    # Select the plant: exact --station code, or a case-insensitive --plant-name substring.
    # The name may match several plants; that is an error, not a pick-the-first.
    if args.station:
        matches = [pl for pl in plants if pl.get("plantCode") == args.station]
    elif args.plant_name:
        q = args.plant_name.lower()
        matches = [pl for pl in plants if q in (pl.get("plantName") or "").lower()]
    else:
        ap.error("--station or --plant-name required (or --list-plants)")
    if len(matches) != 1:
        names = ", ".join(pl.get("plantName", "?") for pl in matches) or "none"
        logger.error("Need exactly one plant match, got %d: %s", len(matches), names)
        return 2
    plant = matches[0]
    code = plant["plantCode"]

    # Date range: --to defaults to yesterday, --from to the first of that month. A range that
    # includes today is allowed but partial.
    today = datetime.now(tz).date()
    d_to = date.fromisoformat(args.d_to) if args.d_to else today - timedelta(days=1)
    d_from = date.fromisoformat(args.d_from) if args.d_from else d_to.replace(day=1)
    if d_from > d_to:
        ap.error("--from is after --to")
    if d_to >= today:
        logger.warning("Range includes today -- today's figures are partial.")

    logger.info("Report for %s (%s), %s -> %s", plant.get("plantName"), code, d_from, d_to)

    # Pull (API calls; section failures are recorded, not raised), analyse, then write.
    days = pull_station_days(p, code, d_from, d_to, tz)
    invs, inv_days = [], {}
    if not args.skip_inverters:
        invs = pull_inverters(p, code)
        if invs:
            inv_days = pull_inverter_days(p, invs, d_from, d_to, tz)
    alarms = pull_alarms(p, code, d_from, d_to, tz)

    summary = analyse(plant, days, invs, inv_days, alarms, d_from, d_to)
    summary["errors"] = p.errors
    md = render_md(summary, p.errors)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{_slug(plant.get('plantName', code))}_{d_from}_{d_to}"
    (out / f"{stem}_raw.json").write_text(json.dumps(p.raw, indent=2, default=str))
    (out / f"{stem}_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    (out / f"{stem}.md").write_text(md)

    logger.info("Wrote %s/{%s_raw.json, %s_summary.json, %s.md}", out, stem, stem, stem)
    if p.errors:
        logger.warning("Partial report -- sections failed: %s", ", ".join(p.errors))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())