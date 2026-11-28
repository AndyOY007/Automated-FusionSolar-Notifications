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
    peak_pv             : {kw, time_utc} highest polled PV power today (NBI 5-min device history)
    peak_load           : {kw, time_utc} highest polled site load today (pv - grid - battery)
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
from datetime import datetime, timedelta, timezone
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


def _peak_entry(kw: Optional[float], ts: Optional[str]) -> dict:
    """{kw, time_utc} for one peak; both None when there is no reading."""
    return {"kw": round(kw, 2) if kw is not None else None, "time_utc": ts}


def compute_polled_peaks(day: str, db_path=None) -> dict:
    """FALLBACK: peak PV power and peak load for one UTC day, from the polled snapshots table.
    Used only when compute_day_peaks() cannot get the device history.

    The NBI real-time call only returns energy accumulators, so instantaneous peaks come from
    the readings the heartbeat poller stores. Load is derived per reading as
    pv_power_kw - grid_power_kw (grid is signed: negative importing), the same formula as the
    client's load_estimate_kw minus the battery term, which is not stored. The peak is therefore
    the highest *polled* value: a spike between two polls is not seen.

    Args:
        day: "YYYY-MM-DD" (UTC), the summary's date.
        db_path: optional database path; default is storage.get_db_path().

    Returns:
        {"plants": {plant_id: {"peak_pv": {kw, time_utc}, "peak_load": {kw, time_utc}}},
         "fleet": {"peak_pv": ..., "peak_load": ...}}. Fleet peaks sum the plants that reported
        in the same poll, so they are the fleet's simultaneous peak, not a sum of plant peaks.
        Empty dicts when the database is missing or unreadable -- never raises, so the daily
        report is sent without peaks rather than not at all.
    """
    empty = {"plants": {}, "fleet": {}}
    next_day = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        import storage
        conn = storage.connect_readonly(db_path)
    except Exception:
        logger.warning("Peak power unavailable: snapshot database could not be opened.")
        return empty

    try:
        rows = conn.execute(
            "SELECT s.ts_utc, s.plant_id, s.active_power_kw, s.grid_power_kw FROM snapshots s "
            "JOIN poll_runs p ON p.id = s.run_id "
            "WHERE p.success = 1 AND s.ts_utc >= ? AND s.ts_utc < ?",
            (f"{day}T00:00:00Z", f"{next_day}T00:00:00Z"),
        ).fetchall()
    except Exception:
        logger.warning("Peak power unavailable: snapshot query failed.", exc_info=True)
        return empty
    finally:
        conn.close()

    plant_peaks: dict = {}
    fleet_by_ts: dict = {}   # ts -> [pv_sum, load_sum, any_pv, any_load]
    for ts, pid, pv, grid in rows:
        pv = _safe_float(pv)
        grid = _safe_float(grid)
        load = pv - grid if (pv is not None and grid is not None) else None
        pk = plant_peaks.setdefault(pid, {"pv": (None, None), "load": (None, None)})
        if pv is not None and (pk["pv"][0] is None or pv > pk["pv"][0]):
            pk["pv"] = (pv, ts)
        if load is not None and (pk["load"][0] is None or load > pk["load"][0]):
            pk["load"] = (load, ts)
        agg = fleet_by_ts.setdefault(ts, [0.0, 0.0, False, False])
        if pv is not None:
            agg[0] += pv
            agg[2] = True
        if load is not None:
            agg[1] += load
            agg[3] = True

    fleet_pv = (None, None)
    fleet_load = (None, None)
    for ts, (pv_sum, load_sum, any_pv, any_load) in fleet_by_ts.items():
        if any_pv and (fleet_pv[0] is None or pv_sum > fleet_pv[0]):
            fleet_pv = (pv_sum, ts)
        if any_load and (fleet_load[0] is None or load_sum > fleet_load[0]):
            fleet_load = (load_sum, ts)

    return {
        "plants": {
            pid: {"peak_pv": _peak_entry(*pk["pv"]), "peak_load": _peak_entry(*pk["load"])}
            for pid, pk in plant_peaks.items()
        },
        "fleet": {"peak_pv": _peak_entry(*fleet_pv), "peak_load": _peak_entry(*fleet_load)},
    }


def compute_day_peaks(client, plants: list, day: str) -> dict:
    """Actual peak PV power and peak load for the UTC day so far, from the NBI's stored
    5-minute device history (getDevHistoryKpi), not from our own polls.

    Every PV inverter, grid meter and battery of every plant is fetched for [00:00 UTC, now].
    Samples are bucketed to 5 minutes and summed per plant: PV = sum of inverter active_power,
    load = PV - grid - battery (grid signed: negative importing; battery positive charging),
    as in the client's load_estimate_kw. Load needs both PV and grid in the bucket. The fleet
    peak sums the plants in the same bucket (the fleet's simultaneous peak).

    Returns the same shape as compute_polled_peaks() plus "source": "history". On any API or
    network failure it logs and falls back to compute_polled_peaks(), with "source": "polled",
    so the report still goes out.
    """
    import requests.exceptions
    from client import (DEVICE_TYPE_REGISTRY, MAX_DEVICES_PER_HISTORY_CALL, FusionSolarAPIError,
                        _chunked)

    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    BUCKET_MS = 300_000

    try:
        codes = [p["plantCode"] for p in plants]
        devices = []
        for chunk in _chunked(codes, 100):
            devices.extend(client.get_device_list(chunk).get("data") or [])

        by_type: dict = {}
        for dev in devices:
            if dev.get("devTypeId") in DEVICE_TYPE_REGISTRY:
                by_type.setdefault(dev["devTypeId"], []).append(dev)

        # plant -> bucket -> {"pv": x, "grid": x, "batt": x}; a key is absent until seen.
        buckets: dict = {}
        for type_id, devs in by_type.items():
            info = DEVICE_TYPE_REGISTRY[type_id]
            cat = {"pv": "pv", "grid": "grid", "battery": "batt"}[info["category"]]
            station_of = {d["id"]: d.get("stationCode") for d in devs}
            for chunk in _chunked(list(station_of), MAX_DEVICES_PER_HISTORY_CALL):
                resp = client.get_device_history(chunk, type_id, start_ms, end_ms)
                for row in resp.get("data") or []:
                    raw = (row.get("dataItemMap") or {}).get(info["power_key"])
                    kw = _safe_float(raw)
                    plant = station_of.get(row.get("devId"))
                    if kw is None or plant is None or row.get("collectTime") is None:
                        continue
                    if info["power_unit"] == "W":
                        kw /= 1000.0
                    b = buckets.setdefault(plant, {}).setdefault(
                        int(row["collectTime"]) // BUCKET_MS, {})
                    b[cat] = b.get(cat, 0.0) + kw
    except (FusionSolarAPIError, requests.exceptions.RequestException) as exc:
        logger.warning("Device history unavailable (%s); falling back to polled peaks.", exc)
        out = compute_polled_peaks(day)
        out["source"] = "polled"
        return out

    def stamp(bucket: int) -> str:
        return datetime.fromtimestamp(bucket * BUCKET_MS / 1000, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    plant_out: dict = {}
    fleet: dict = {}   # bucket -> [pv_sum, load_sum, any_pv, any_load]
    for plant, per_bucket in buckets.items():
        best_pv = (None, None)
        best_load = (None, None)
        for bucket, v in per_bucket.items():
            pv = v.get("pv")
            load = (pv - v["grid"] - v.get("batt", 0.0)) if (pv is not None and "grid" in v) else None
            if pv is not None and (best_pv[0] is None or pv > best_pv[0]):
                best_pv = (pv, stamp(bucket))
            if load is not None and (best_load[0] is None or load > best_load[0]):
                best_load = (load, stamp(bucket))
            agg = fleet.setdefault(bucket, [0.0, 0.0, False, False])
            if pv is not None:
                agg[0] += pv
                agg[2] = True
            if load is not None:
                agg[1] += load
                agg[3] = True
        plant_out[plant] = {"peak_pv": _peak_entry(*best_pv), "peak_load": _peak_entry(*best_load)}

    fleet_pv = (None, None)
    fleet_load = (None, None)
    for bucket, (pv_sum, load_sum, any_pv, any_load) in fleet.items():
        if any_pv and (fleet_pv[0] is None or pv_sum > fleet_pv[0]):
            fleet_pv = (pv_sum, stamp(bucket))
        if any_load and (fleet_load[0] is None or load_sum > fleet_load[0]):
            fleet_load = (load_sum, stamp(bucket))

    return {
        "plants": plant_out,
        "fleet": {"peak_pv": _peak_entry(*fleet_pv), "peak_load": _peak_entry(*fleet_load)},
        "source": "history",
    }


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

    # Stage 4: actual peak PV power and peak load from the NBI's 5-minute device history
    # (falls back to our own polls if the history call fails).
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    peaks = compute_day_peaks(client, plants, date)
    none_peak = _peak_entry(None, None)
    for p in plant_summaries:
        pp = peaks["plants"].get(p["code"], {})
        p["peak_pv"]   = pp.get("peak_pv", none_peak)
        p["peak_load"] = pp.get("peak_load", none_peak)

    return {
        "date":  date,
        "psh":   PEAK_SUN_HOURS,
        "plants": plant_summaries,
        "fleet_total": {
            "generation_kwh":           round(total_generation, 2),
            "consumption_kwh":          round(total_consumption, 2),
            "expected_kwh":             round(total_expected, 2),
            "peak_source":              peaks.get("source"),
            "peak_pv":                  peaks["fleet"].get("peak_pv", none_peak),
            "peak_load":                peaks["fleet"].get("peak_load", none_peak),
            "plants_needing_attention": plants_with_flags,
        },
    }
