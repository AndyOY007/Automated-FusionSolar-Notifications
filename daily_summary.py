"""
Daily energy summary builder.

Fetches today's accumulated energy figures from the NBI API and computes
all analytics in plain Python BEFORE the LLM sees anything. The LLM's
job is purely to narrate pre-computed results -- never to calculate.

Fields returned per plant:
    generation_kwh      : Total PV yield for the day (day_power from API)
    consumption_kwh     : Total site consumption (day_use_energy from API)
    export_kwh          : Energy exported to the grid (day_on_grid_energy)
    import_kwh          : Energy imported from the grid (derived)
    self_consumed_kwh   : PV energy used on-site (derived)
    expected_kwh        : Expected yield (capacity × PSH × efficiency)
    deviation_pct       : (generation - expected) / expected × 100
    performance_ratio   : generation / expected  (0.0 - 1.0)
    flags               : Anomaly flags -- set in Python, narrated by LLM

Flags (set deterministically, never by the LLM):
    zero_generation           : day_power is 0 or None at 8pm
    severe_underperformance   : deviation_pct < -20%
    moderate_underperformance : deviation_pct between -20% and -10%
    high_grid_import          : grid import > total PV generation
    no_consumption_data       : day_use_energy not returned by API
    plant_offline             : real_health_state != 3 (Healthy)

PSH and efficiency:
    Ghana default PSH = 4.5 h/day.
    System efficiency 0.80 accounts for cable/inverter losses, soiling,
    temperature derating. Adjust per site if you have measured data.

Role in the project: pure calculation, no I/O of its own beyond the `client` it is handed.
scheduler.run_llm_report_job() builds the client, calls build_daily_summary() once a day and
pipes the result to llm_report.py (or to its plain-text fallback). The same PSH and efficiency
numbers also appear in health_config.yaml (psh, efficiency) for health_digest.py; the two
copies are independent and must be kept in step by hand.

Units: energies are kWh since local midnight (the API's day_* accumulators), capacity is kWp
as reported by the plant list, percentages are percent. All figures are plant-level totals.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("daily_summary")

# ── Site / location defaults ──────────────────────────────────────────
PEAK_SUN_HOURS: float = 4.5            # kWh/kWp per day assumed for expected yield (Ghana)
SYSTEM_EFFICIENCY_FACTOR: float = 0.80 # multiplier for real-world losses on top of nameplate

# Anomaly thresholds
SEVERE_UNDERPERFORMANCE_PCT: float = -20.0     # deviation_pct below this -> severe_underperformance
MODERATE_UNDERPERFORMANCE_PCT: float = -10.0   # below this (but not severe) -> moderate_underperformance
HIGH_IMPORT_RATIO: float = 1.0   # import > generation triggers flag


def _safe_float(value) -> Optional[float]:
    """float(value), or None if it is None or not numeric (the API sends missing KPIs as null)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _expected_kwh(capacity_kwp: Optional[float]) -> Optional[float]:
    """Expected daily yield in kWh: capacity x PEAK_SUN_HOURS x SYSTEM_EFFICIENCY_FACTOR.
    None when the capacity is missing or not positive."""
    if capacity_kwp is None or capacity_kwp <= 0:
        return None
    return round(capacity_kwp * PEAK_SUN_HOURS * SYSTEM_EFFICIENCY_FACTOR, 2)


def _deviation_pct(generation: float, expected: Optional[float]) -> Optional[float]:
    """(generation - expected) / expected as a percentage to one decimal: negative means below
    expectation. None when there is no positive expected value."""
    if expected is None or expected <= 0:
        return None
    return round((generation - expected) / expected * 100, 1)


def build_plant_summary(plant: dict, rt_data: dict) -> dict:
    """
    Build one plant's daily summary.

    plant   : row from get_all_plants() -- has plantName, plantCode, capacity
    rt_data : plant's dataItemMap from get_real_time_plant_data()

    Returns the per-plant dict described in the module docstring, plus capacity_kwp and
    health_state (real_health_state: 1 disconnected, 2 faulty, 3 healthy). A figure the API did
    not return is None, not 0.
    """
    name     = plant.get("plantName", plant.get("plantCode", "Unknown"))
    code     = plant.get("plantCode")
    capacity = _safe_float(plant.get("capacity"))

    generation  = _safe_float(rt_data.get("day_power"))
    consumption = _safe_float(rt_data.get("day_use_energy"))
    export      = _safe_float(rt_data.get("day_on_grid_energy"))
    health_code = rt_data.get("real_health_state")

    # Derived figures. Solar used on site = generation - export (floored at 0); grid import is
    # whatever the load needed beyond that. Each is None unless its inputs were reported.
    self_consumed = None
    grid_import   = None
    if generation is not None and export is not None:
        self_consumed = round(max(generation - export, 0), 2)
    if consumption is not None and self_consumed is not None:
        grid_import = round(max(consumption - self_consumed, 0), 2)

    # A missing generation is scored as 0 for the deviation (-100 % when an expectation exists);
    # perf_ratio is None, not 0, when generation is 0 or missing.
    expected   = _expected_kwh(capacity)
    deviation  = _deviation_pct(generation or 0, expected)
    perf_ratio = round(generation / expected, 3) if (generation and expected) else None

    # ── Anomaly flags ─────────────────────────────────────────────────
    # Set here, deterministically; the LLM only narrates them.
    flags = []

    # Any health state other than Healthy (3) is flagged "plant_offline", which includes
    # Faulty (2), not only Disconnected (1).
    if health_code is not None and int(health_code) != 3:
        flags.append("plant_offline")

    # zero_generation, or else an underperformance level (severe takes precedence over
    # moderate); both need an expected yield, i.e. a known capacity.
    if generation is None or generation == 0:
        flags.append("zero_generation")
    elif deviation is not None:
        if deviation < SEVERE_UNDERPERFORMANCE_PCT:
            flags.append("severe_underperformance")
        elif deviation < MODERATE_UNDERPERFORMANCE_PCT:
            flags.append("moderate_underperformance")

    if consumption is None:
        flags.append("no_consumption_data")

    # High grid import: the plant drew more from the grid than it generated.
    if grid_import is not None and generation is not None and generation > 0:
        if grid_import > generation * HIGH_IMPORT_RATIO:
            flags.append("high_grid_import")

    return {
        "name":              name,
        "code":              code,
        "capacity_kwp":      capacity,
        "generation_kwh":    round(generation, 2) if generation is not None else None,
        "expected_kwh":      expected,
        "deviation_pct":     deviation,
        "performance_ratio": perf_ratio,
        "consumption_kwh":   round(consumption, 2) if consumption is not None else None,
        "export_kwh":        round(export, 2) if export is not None else None,
        "self_consumed_kwh": self_consumed,
        "import_kwh":        grid_import,
        "flags":             flags,
        "health_state":      int(health_code) if health_code is not None else None,
    }


def build_daily_summary(client) -> dict:
    """
    Fetches today's accumulated energy data for the full fleet and returns
    a structured summary dict ready to pass to the LLM or fallback template.

    Uses get_real_time_plant_data() which already returns accumulated daily
    figures (day_power, day_use_energy, day_on_grid_energy) -- no extra
    API endpoint needed beyond what the regular fleet snapshot already uses.

    Args:
        client: a logged-in FusionSolarNBIClient; makes a plant-list call and one plant-data
            call per 100 plants.

    Returns:
        {date (UTC, YYYY-MM-DD), psh, plants: [build_plant_summary() dicts], fleet_total:
        {generation_kwh, consumption_kwh, expected_kwh, plants_needing_attention: [names]}}.
        Fleet consumption and expected totals leave out plants with no such figure, so they
        can cover fewer plants than the generation total.

    Raises:
        FusionSolarAPIError: from the client calls; not caught here (the scheduler job
            catches it).
    """
    logger.info("Building daily summary...")

    plants = client.get_all_plants()
    station_codes = [p["plantCode"] for p in plants]
    plant_by_code = {p["plantCode"]: p for p in plants}

    # Stage 1: daily-accumulated KPIs for every plant, one call per 100 plants, kept as
    # {stationCode: dataItemMap}. (Imports the client module's private chunk helper.)
    from client import _chunked
    rt_rows_by_code: dict[str, dict] = {}
    for chunk in _chunked(station_codes, 100):
        resp = client.get_real_time_plant_data(chunk)
        for row in resp.get("data") or []:
            rt_rows_by_code[row["stationCode"]] = row.get("dataItemMap") or {}

    # Stage 2: one summary per plant; a plant missing from the KPI response gets an empty
    # dataItemMap, so all its figures are None and it is flagged zero_generation.
    plant_summaries = []
    for code in station_codes:
        plant   = plant_by_code[code]
        rt_data = rt_rows_by_code.get(code, {})
        summary = build_plant_summary(plant, rt_data)
        plant_summaries.append(summary)

        if summary["flags"]:
            logger.info("  %s — flags: %s", summary["name"], summary["flags"])
        else:
            logger.info(
                "  %s — %.1f kWh / %.1f kWh expected",
                summary["name"],
                summary["generation_kwh"] or 0,
                summary["expected_kwh"] or 0,
            )

    # Stage 3: fleet totals. A None figure counts as 0 in the generation sum.
    total_generation  = sum(p["generation_kwh"]  or 0 for p in plant_summaries)
    total_consumption = sum(
        p["consumption_kwh"] or 0 for p in plant_summaries
        if p["consumption_kwh"] is not None
    )
    total_expected = sum(
        p["expected_kwh"] or 0 for p in plant_summaries
        if p["expected_kwh"] is not None
    )
    plants_with_flags = [p["name"] for p in plant_summaries if p["flags"]]

    return {
        "date":  datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "psh":   PEAK_SUN_HOURS,
        "plants": plant_summaries,
        "fleet_total": {
            "generation_kwh":           round(total_generation, 2),
            "consumption_kwh":          round(total_consumption, 2),
            "expected_kwh":             round(total_expected, 2),
            "plants_needing_attention": plants_with_flags,
        },
    }
