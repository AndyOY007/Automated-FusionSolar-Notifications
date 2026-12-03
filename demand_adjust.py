"""
Demand-adjusted, confidence-weighted performance average (spec: health_analysis.md).

The plants are grid-tied, zero-export, no battery. When the facility uses less than the array
could make, the inverter curtails to avoid export, so kWh/kWp drops without anything being wrong
with the plant. This module scores each day's evidence that a low yield was demand-driven and
turns that into a weight for the 7-day average.

Pure functions only: no I/O, no clock, no database. dashboard_data.py feeds them rows from
daily_plant_stats; every threshold lives in DEFAULTS and can be overridden from the
`demand_adjustment:` section of health_config.yaml (load_config), so nothing here is edited to
retune.

Units: energies kWh, specific yield kWh/kWp, ratios as fractions (0.7 = 70 %).

Per-day pipeline (classify_day):
    1. validate  -- missing/invalid production or capacity -> INVALID; production counted only
                    when the rollup's data_quality is full/partial and yield is above the
                    down-day floor (same rule the original average used).
    2. balance   -- pv + import - export vs consumption; outside tolerance -> DATA_ERROR.
    3. adequacy  -- consumption / reference consumption (30-day, weekday/weekend aware).
    4. contribution -- pv / consumption.
    5. demand-limited when ALL of: adequacy < 0.70, contribution >= 0.80, export ~ 0, balance ok.
    6. weight    -- demand-limited: 0 (A<0.5), 2A-1 (0.5<=A<1), 1 (A>=1); every other valid day 1.0.

Weighted MA = sum(sy*w) / sum(w) over valid days in the trailing 7 calendar days, reported only
when sum(w) >= 4.0; otherwise INSUFFICIENT DATA (never HEALTHY).

Grid import is not metered by the API. When no independent figure is given it is derived as
consumption - pv + export (floored at 0), which makes the balance check tautological except
where the derivation had to be floored (pv - export > consumption: the plant "exported" more
energy to the load than the load used). See the docs for what this means for DATA ERROR.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

DEFAULTS = {
    # energy balance (spec 4)
    "balance_tolerance": 0.10,          # |expected - actual| / actual above this -> DATA ERROR
    # reference consumption (spec 5)
    "reference_days": 30,               # trailing days averaged
    "reference_min_days": 7,            # fewer valid days -> no reference (adequacy unknown)
    "reference_min_same_type": 3,       # weekday/weekend-specific mean needs this many days,
                                        # else the all-days mean is used
    # demand-limited detection (spec 7)
    "adequacy_max": 0.70,               # consumption adequacy must be below this
    "contribution_min": 0.80,           # solar contribution ratio must be at least this
    "export_tol_kwh": 1.0,              # export <= max(this, export_tol_frac * pv) is "zero"
    "export_tol_frac": 0.01,
    # confidence weight (spec 8): W = 0 below zero_below, 2A-1 up to full_at, 1 above
    "weight_zero_below": 0.50,
    "weight_full_at": 1.00,
    # weighted moving average (spec 9)
    "window_days": 7,
    "min_effective_weight": 4.0,        # sum of weights needed, else INSUFFICIENT DATA
    # day validity, same rule the original average used
    "down_day_fraction": 0.10,          # yield below this share of the month's benchmark = down
    "counted_quality": ["full", "partial"],
    # health classification (spec 10): existing thresholds kept
    "healthy_ratio": 0.85,              # weighted MA / benchmark at or above -> healthy side
    "critical_ratio": 0.60,             # below -> WARNING with severity critical
    "watch_margin": 0.05,               # healthy_ratio .. healthy_ratio+margin -> WATCH
    # a plant is flagged DEMAND-LIMITED (diagnostic) when this many of its last window days are
    "diagnostic_min_days": 2,
}

# Day flags (daily, operational data quality) and health statuses (performance) are separate
# fields so a data problem never overwrites a performance verdict or the other way round.
FLAG_OK = "OK"
FLAG_DEMAND_LIMITED = "DEMAND-LIMITED"
FLAG_DATA_ERROR = "DATA ERROR"
FLAG_NO_CONSUMPTION = "NO CONSUMPTION DATA"   # cannot assess demand; treated as a normal day
FLAG_INVALID = "INVALID"                      # unusable for the average (missing, poor, down)

HEALTHY, WATCH, WARNING = "HEALTHY", "WATCH", "WARNING"
INSUFFICIENT, NOT_PRODUCING = "INSUFFICIENT DATA", "NOT PRODUCING"


def load_config(overrides: Optional[dict] = None) -> dict:
    """DEFAULTS with `overrides` (e.g. the health_config.yaml section) applied. Unknown keys are
    kept so a typo is visible in the output rather than silently dropped."""
    cfg = dict(DEFAULTS)
    cfg.update(overrides or {})
    return cfg


def _num(x) -> Optional[float]:
    """x as a finite float, else None (None, NaN, inf, non-numeric)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def confidence_weight(adequacy: Optional[float], cfg: dict) -> float:
    """Spec 8 for a demand-limited day: 0 below `weight_zero_below`, linear 2A-1 up to
    `weight_full_at`, 1 beyond. The linear part is the line through (zero_below, 0) and
    (full_at, 1), which is exactly 2A-1 with the default 0.5 / 1.0. A missing adequacy gets
    weight 1 (nothing supports down-weighting it)."""
    if adequacy is None:
        return 1.0
    lo, hi = cfg["weight_zero_below"], cfg["weight_full_at"]
    if adequacy < lo:
        return 0.0
    if adequacy >= hi:
        return 1.0
    return (adequacy - lo) / (hi - lo)


def energy_balance(pv: Optional[float], consumption: Optional[float], export: Optional[float],
                   imported: Optional[float], cfg: dict) -> dict:
    """Spec 4: expected consumption = pv + import - export, against the reported consumption.

    Returns {ok: True|False|None, error: fraction|None, import_kwh, import_source}.
    ok is None (not verifiable) when pv, consumption or export is missing or consumption is not
    positive; that is not a failure. `imported` is an independently metered import; when None it
    is derived as consumption - pv + export, floored at 0 (import_source "derived")."""
    out = {"ok": None, "error": None, "import_kwh": None, "import_source": None}
    pv, consumption, export, imported = _num(pv), _num(consumption), _num(export), _num(imported)
    if pv is None or consumption is None or export is None or consumption <= 0:
        return out
    if imported is None:
        imported, out["import_source"] = max(0.0, consumption - pv + export), "derived"
    else:
        out["import_source"] = "metered"
    expected = pv + imported - export
    err = abs(expected - consumption) / consumption
    out.update(ok=err <= cfg["balance_tolerance"], error=err, import_kwh=imported)
    return out


def reference_consumption(history: dict, day: date, cfg: dict) -> Optional[float]:
    """Spec 5: mean consumption over the `reference_days` before `day` (the day itself is not
    in its own reference), from `history` = {date: kWh} that must already hold ONLY valid
    readings (no missing days, no DATA ERROR days).

    Weekday/weekend aware: the mean of earlier days of the same kind (Mon-Fri vs Sat/Sun) when
    there are at least `reference_min_same_type` of them, else the mean of all days in the
    window. None when fewer than `reference_min_days` valid days exist or the mean is not
    positive (so adequacy is never computed against zero or a negative reference)."""
    window = [(d, v) for d, v in history.items()
              if 1 <= (day - d).days <= cfg["reference_days"] and _num(v) is not None and v > 0]
    if len(window) < cfg["reference_min_days"]:
        return None
    same = [v for d, v in window if (d.weekday() >= 5) == (day.weekday() >= 5)]
    vals = same if len(same) >= cfg["reference_min_same_type"] else [v for _, v in window]
    ref = sum(vals) / len(vals)
    return ref if ref > 0 else None


def classify_day(row: dict, day: date, reference: Optional[float], bench: Optional[float],
                 cfg: dict) -> dict:
    """Everything the average needs about one plant-day.

    `row` is a daily_plant_stats row (energy_kwh, kwp, specific_yield, data_quality, and the
    optional consumption_kwh, export_kwh, import_kwh); `reference` the day's reference
    consumption from reference_consumption(); `bench` the month's expected kWh/kWp.

    Returns {valid, flag, weight, adequacy, contribution, demand_limited, balance_error,
    balance_ok, import_source, import_kwh, reference} (the last two None until the day passes the
    validity checks). `valid` is whether the day may enter the average at all; an
    invalid day has weight 0 and flag INVALID (missing/poor/down) or DATA ERROR. A valid day
    with no consumption data keeps weight 1.0 and flag NO CONSUMPTION DATA: the original
    behaviour, not a guess."""
    res = {"valid": False, "flag": FLAG_INVALID, "weight": 0.0, "adequacy": None,
           "contribution": None, "demand_limited": False, "balance_error": None,
           "balance_ok": None, "import_source": None, "import_kwh": None, "reference": None}
    sy, pv, kwp = _num(row.get("specific_yield")), _num(row.get("energy_kwh")), _num(row.get("kwp"))
    if sy is None or sy < 0 or kwp is None or kwp <= 0:
        return res
    if row.get("data_quality") not in cfg["counted_quality"]:
        return res
    if bench and sy < cfg["down_day_fraction"] * bench:
        return res

    cons, export = _num(row.get("consumption_kwh")), _num(row.get("export_kwh"))
    bal = energy_balance(pv, cons, export, row.get("import_kwh"), cfg)
    res.update(balance_error=bal["error"], balance_ok=bal["ok"], import_source=bal["import_source"],
               import_kwh=bal["import_kwh"], reference=reference)
    if bal["ok"] is False:
        res["flag"] = FLAG_DATA_ERROR              # not valid: reconciliation failed
        return res

    res.update(valid=True, weight=1.0, flag=FLAG_NO_CONSUMPTION if bal["ok"] is None else FLAG_OK)
    if bal["ok"] is None:
        return res                                  # consumption/export unknown: no demand view

    if reference is not None and reference > 0:
        res["adequacy"] = cons / reference
    res["contribution"] = (pv / cons) if (pv is not None and cons > 0) else None

    export_zero = export <= max(cfg["export_tol_kwh"], cfg["export_tol_frac"] * (pv or 0.0))
    if (res["adequacy"] is not None and res["contribution"] is not None
            and res["adequacy"] < cfg["adequacy_max"]
            and res["contribution"] >= cfg["contribution_min"] and export_zero):
        res.update(demand_limited=True, flag=FLAG_DEMAND_LIMITED,
                   weight=confidence_weight(res["adequacy"], cfg))
    return res


def weighted_ma(days: dict, end: date, cfg: dict) -> dict:
    """Spec 9 over the `window_days` calendar days ending on `end` (inclusive).

    `days` is {date: {"sy": float, "weight": float, "valid": bool}}. Invalid and missing days
    contribute nothing (a missing day is absent, never a zero). Returns
    {value, weight_sum, n (valid days, any weight), sufficient}; value is None unless sum(weights) >= min_effective_weight
    (and positive)."""
    num = den = 0.0
    n = 0
    for k in range(cfg["window_days"]):
        d = days.get(end - timedelta(days=k))
        if not d or not d["valid"]:
            continue
        n += 1                                      # valid day, even if its weight is 0
        num += d["sy"] * d["weight"]
        den += d["weight"]
    ok = den >= cfg["min_effective_weight"] and den > 0
    return {"value": round(num / den, 3) if ok else None, "weight_sum": round(den, 3),
            "n": n, "sufficient": ok}


def health_status(ma: dict, bench: Optional[float], ever_valid: bool, cfg: dict) -> dict:
    """Spec 10 performance status from a weighted_ma() result.

    Returns {health, severity, vs_bench}. Existing thresholds are kept: >= healthy_ratio of the
    benchmark is on track, below it WARNING, below critical_ratio WARNING with severity
    'critical'. WATCH is the band just above healthy_ratio (width watch_margin; 0 disables it).
    An insufficient window is INSUFFICIENT DATA, or NOT PRODUCING when the window holds fewer
    than 3 valid days although the plant has had valid days before (the original 'down' case,
    kept so a dead plant is not hidden behind 'insufficient'). A window with 3+ valid days but
    too little weight (prolonged low demand) stays INSUFFICIENT DATA."""
    if not ma["sufficient"]:
        return {"health": NOT_PRODUCING if (ever_valid and ma["n"] < 3) else INSUFFICIENT,
                "severity": None, "vs_bench": None}
    if not bench:
        return {"health": INSUFFICIENT, "severity": None, "vs_bench": None}
    ratio = ma["value"] / bench
    if ratio < cfg["critical_ratio"]:
        return {"health": WARNING, "severity": "critical", "vs_bench": round(ratio, 3)}
    if ratio < cfg["healthy_ratio"]:
        return {"health": WARNING, "severity": "warning", "vs_bench": round(ratio, 3)}
    if ratio < cfg["healthy_ratio"] + cfg["watch_margin"]:
        return {"health": WATCH, "severity": None, "vs_bench": round(ratio, 3)}
    return {"health": HEALTHY, "severity": None, "vs_bench": round(ratio, 3)}
