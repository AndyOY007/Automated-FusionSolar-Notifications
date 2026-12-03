"""
Tests for the demand-adjusted weighted moving average (demand_adjust.py, its use in
dashboard_data.py, and the consumption capture in storage.py / rollup.py). Scenarios A-F are
those of health_analysis.md section 12. Synthetic data, no network.

Run: .venv/bin/python -m pytest test_demand_adjust.py
"""

import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

import dashboard_data
import demand_adjust as da
import rollup
import storage

CFG = da.load_config()
START = date(2026, 10, 1)          # October: benchmark 3.5 kWh/kWp all month
KWP = 100
BENCH = 3.5
NORMAL_USE = 500.0                 # kWh/day, the facility's normal consumption
N_DAYS = 31


def day_row(i, sy=3.4, use=NORMAL_USE, export=0.0, imported=None, quality="full",
            energy="auto", kwp=KWP):
    """One daily_plant_stats row for day index i. energy 'auto' = sy x kWp."""
    pv = sy * kwp if energy == "auto" else energy
    return {"date_utc": (START + timedelta(days=i)).isoformat(), "plant_id": "P", "plant_name": "Plant",
            "kwp": kwp, "energy_kwh": pv, "peak_power_kw": 50,
            "specific_yield": (pv / kwp if (pv is not None and kwp) else None),
            "data_quality": quality, "consumption_kwh": use, "export_kwh": export,
            "import_kwh": imported}


def history(tail):
    """31 days: normal days 0..(30-len(tail)), then the `tail` rows (dicts from day_row, whose
    index is filled in by position)."""
    n_normal = N_DAYS - len(tail)
    rows = [day_row(i) for i in range(n_normal)]
    for k, spec in enumerate(tail):
        spec = dict(spec)
        rows.append(day_row(n_normal + k, **spec))
    return rows


def last_day(rows):
    p = dashboard_data.build_payload(rows, cfg=CFG)["plants"][0]
    return p["days"][-1], p["summary"]


# ---- unit: the weight function (spec 8) ------------------------------------------------------

@pytest.mark.parametrize("a,w", [(0.0, 0), (0.49, 0), (0.50, 0), (0.60, 0.2), (0.75, 0.5),
                                 (0.99, 0.98), (1.0, 1), (1.5, 1), (None, 1)])
def test_confidence_weight_curve(a, w):
    assert da.confidence_weight(a, CFG) == pytest.approx(w)


# ---- unit: energy balance (spec 4) -----------------------------------------------------------

def test_balance_metered_import_within_and_outside_tolerance():
    ok = da.energy_balance(400, 500, 0, 100, CFG)
    assert ok["ok"] and ok["error"] == pytest.approx(0) and ok["import_source"] == "metered"
    off = da.energy_balance(340, 500, 0, 50, CFG)        # expected 390 vs 500: 22 %
    assert off["ok"] is False and off["error"] == pytest.approx(0.22)


def test_balance_derived_import_only_fails_when_it_had_to_be_floored():
    assert da.energy_balance(300, 500, 0, None, CFG)["ok"]            # import 200, balances
    bad = da.energy_balance(400, 300, 0, None, CFG)                   # pv alone exceeds load
    assert bad["ok"] is False and bad["import_source"] == "derived"
    assert da.energy_balance(305, 300, 0, None, CFG)["ok"]            # 1.7 % over: tolerated


@pytest.mark.parametrize("pv,use,exp", [(None, 500, 0), (300, None, 0), (300, 500, None),
                                        (300, 0, 0), (300, -5, 0), (float("nan"), 500, 0)])
def test_balance_missing_or_invalid_inputs_are_unverifiable_not_failures(pv, use, exp):
    assert da.energy_balance(pv, use, exp, None, CFG)["ok"] is None


# ---- unit: reference consumption (spec 5) ----------------------------------------------------

def test_reference_excludes_the_day_itself_and_old_days():
    d = date(2026, 10, 31)
    hist = {d - timedelta(days=k): 500.0 for k in range(1, 9)}
    hist[d] = 50.0                                   # the day itself: ignored
    hist[d - timedelta(days=45)] = 5000.0            # outside the 30-day window: ignored
    assert da.reference_consumption(hist, d, CFG) == pytest.approx(500.0)


def test_reference_is_weekday_weekend_aware():
    sat = date(2026, 10, 31)                          # a Saturday
    assert sat.weekday() == 5
    hist = {}
    for k in range(1, 29):
        d = sat - timedelta(days=k)
        hist[d] = 200.0 if d.weekday() >= 5 else 600.0
    assert da.reference_consumption(hist, sat, CFG) == pytest.approx(200.0)       # weekend vs weekend
    mon = date(2026, 11, 2)
    assert da.reference_consumption(hist, mon, CFG) == pytest.approx(600.0)       # weekday vs weekday


def test_reference_falls_back_to_all_days_without_enough_same_type_days():
    sat = date(2026, 10, 31)
    hist = {sat - timedelta(days=k): 400.0 for k in (1, 2, 3, 4, 5, 6)}           # one Sunday only
    hist[sat - timedelta(days=7)] = 700.0                                          # previous Saturday
    vals = list(hist.values())
    assert da.reference_consumption(hist, sat, CFG) == pytest.approx(sum(vals) / len(vals))


def test_reference_none_with_too_little_history_or_nonpositive_values():
    d = date(2026, 10, 31)
    assert da.reference_consumption({d - timedelta(days=k): 500 for k in range(1, 5)}, d, CFG) is None
    assert da.reference_consumption({d - timedelta(days=k): 0 for k in range(1, 15)}, d, CFG) is None
    assert da.reference_consumption({d - timedelta(days=k): -50 for k in range(1, 15)}, d, CFG) is None
    assert da.reference_consumption({}, d, CFG) is None


# ---- unit: demand-limited detection needs ALL four conditions (spec 7) -----------------------

def classify(use, pv=180.0, export=0.0, imported=None, ref=500.0):
    row = day_row(0, energy=pv, use=use, export=export, imported=imported)
    return da.classify_day(row, date(2026, 10, 14), ref, BENCH, CFG)


def test_demand_limited_when_all_conditions_hold():
    c = classify(use=300, pv=250)                      # A 0.6, contribution 0.83, export 0
    assert c["demand_limited"] and c["flag"] == da.FLAG_DEMAND_LIMITED
    assert c["weight"] == pytest.approx(0.2)
    assert c["adequacy"] == pytest.approx(0.6) and c["contribution"] == pytest.approx(250 / 300)


@pytest.mark.parametrize("kw,why", [
    (dict(use=400, pv=300), "adequacy 0.8 is not below 0.70"),
    (dict(use=300, pv=150), "contribution 0.5 is below 0.80"),
    (dict(use=300, pv=290, export=30), "export is not approximately zero"),
])
def test_each_condition_alone_blocks_demand_limited(kw, why):
    c = classify(**kw)
    assert not c["demand_limited"], why
    assert c["weight"] == 1.0 and c["flag"] == da.FLAG_OK


def test_failed_balance_blocks_demand_limited():
    c = classify(use=300, pv=250, imported=0.0, export=0.0)    # expected 250 vs 300: 17 %
    assert c["flag"] == da.FLAG_DATA_ERROR and not c["valid"] and not c["demand_limited"]


def test_low_consumption_without_supporting_evidence_is_not_demand_limited():
    """Spec 7: low consumption alone never discounts a day."""
    c = classify(use=300, pv=120)                      # A 0.6 but solar only supplies 40 %
    assert c["weight"] == 1.0 and not c["demand_limited"]


# ---- unit: weighted average and status -------------------------------------------------------

def test_weighted_ma_formula_and_minimum_weight():
    end = date(2026, 10, 7)
    obs = {end - timedelta(days=k): {"sy": 3.0, "weight": 1.0, "valid": True} for k in range(7)}
    obs[end] = {"sy": 1.0, "weight": 0.5, "valid": True}
    ma = da.weighted_ma(obs, end, CFG)
    assert ma["value"] == pytest.approx((6 * 3.0 + 1.0 * 0.5) / 6.5, abs=1e-3)
    assert ma["weight_sum"] == pytest.approx(6.5) and ma["sufficient"]
    thin = {end - timedelta(days=k): {"sy": 3.0, "weight": 1.0, "valid": True} for k in range(3)}
    ma = da.weighted_ma(thin, end, CFG)
    assert ma["value"] is None and not ma["sufficient"]
    assert da.health_status(ma, BENCH, True, CFG)["health"] != da.HEALTHY


def test_missing_and_invalid_days_are_not_zeros():
    end = date(2026, 10, 7)
    obs = {end - timedelta(days=k): {"sy": 3.0, "weight": 1.0, "valid": True} for k in (0, 1, 2, 4, 5)}
    obs[end - timedelta(days=3)] = {"sy": 0.0, "weight": 0.0, "valid": False}     # invalid: ignored
    assert da.weighted_ma(obs, end, CFG)["value"] == pytest.approx(3.0)           # day 6 missing too


def test_health_bands_keep_existing_thresholds():
    ma = lambda v: {"value": v, "weight_sum": 7, "n": 7, "sufficient": True}
    assert da.health_status(ma(3.5), BENCH, True, CFG)["health"] == da.HEALTHY            # 1.00
    assert da.health_status(ma(3.1), BENCH, True, CFG)["health"] == da.WATCH              # 0.886
    w = da.health_status(ma(2.8), BENCH, True, CFG)                                       # 0.80
    assert w["health"] == da.WARNING and w["severity"] == "warning"
    c = da.health_status(ma(1.5), BENCH, True, CFG)                                       # 0.43
    assert c["health"] == da.WARNING and c["severity"] == "critical"


def test_config_overrides_change_behaviour_without_touching_code():
    strict = da.load_config({"adequacy_max": 0.50})
    row = day_row(0, energy=250, use=300)
    assert da.classify_day(row, date(2026, 10, 14), 500.0, BENCH, strict)["weight"] == 1.0
    assert da.classify_day(row, date(2026, 10, 14), 500.0, BENCH, CFG)["weight"] == pytest.approx(0.2)


# ---- scenarios A-F through the full dashboard payload ----------------------------------------

def test_scenario_a_normal_operation():
    day, s = last_day(history([]))
    assert day["weight"] == 1.0 and not day["demand_limited"]
    assert day["adequacy"] == pytest.approx(1.0)
    assert s["health"] == da.HEALTHY and s["status"] == "good"
    assert s["ma_wtd"] == pytest.approx(s["ma_short"])            # identical when nothing is adjusted
    assert s["diagnostic"] is None and s["data_status"] is None


def test_scenario_b_reduced_consumption_does_not_raise_a_false_warning():
    low = dict(sy=2.5, use=300.0)                                  # A 0.6, contribution 0.83, no export
    rows = history([low, low, low])
    day, s = last_day(rows)
    assert day["demand_limited"] and day["weight"] < 1.0
    assert s["health"] in (da.HEALTHY, da.WATCH)                   # weighted: no warning
    assert s["ma_wtd"] > s["ma_short"]                             # the old average was dragged down
    assert s["diagnostic"] == da.FLAG_DEMAND_LIMITED


def test_scenario_b_old_average_would_have_warned():
    """The point of the change: same data, simple average falls below the 0.85 threshold."""
    low = dict(sy=2.4, use=300.0, export=0.0)       # pv 240 = 80 % of load
    day, s = last_day(history([low] * 4))
    assert s["ma_short"] / BENCH < 0.85                            # legacy: warning
    assert s["health"] != da.WARNING                               # new: not a performance warning


def test_scenario_c_genuine_underperformance_is_still_detected():
    bad = dict(sy=1.5, use=NORMAL_USE)                             # normal demand, weak solar
    rows = history([bad] * 5)
    day, s = last_day(rows)
    assert day["weight"] == 1.0 and not day["demand_limited"]
    assert s["health"] == da.WARNING and s["severity"] == "critical"
    assert s["diagnostic"] is None


def test_scenario_d_prolonged_low_consumption_is_insufficient_data():
    low = dict(sy=1.8, use=200.0)                                  # A ~0.4 -> weight 0
    day, s = last_day(history([low] * 7))
    assert day["weight"] == 0.0 and day["demand_limited"]
    assert s["weight_sum"] < 4.0
    assert s["health"] == da.INSUFFICIENT
    assert s["ma_wtd"] is None
    assert s["health"] not in (da.HEALTHY, da.WARNING)


def test_scenario_e_energy_balance_discrepancy_is_data_error():
    bad = dict(sy=3.4, use=NORMAL_USE, imported=50.0)              # 340 + 50 vs 500: 22 %
    rows = history([bad])
    day, s = last_day(rows)
    assert day["flag"] == da.FLAG_DATA_ERROR and day["weight"] == 0.0
    assert s["data_status"] == da.FLAG_DATA_ERROR
    # operational data quality does not overwrite the performance verdict (6 good days remain)
    assert s["health"] == da.HEALTHY


def test_scenario_e_data_error_day_never_enters_the_average_or_the_reference():
    rows = history([dict(sy=0.9 * BENCH, use=NORMAL_USE, imported=0.0)])       # bad AND low
    day, s = last_day(rows)
    assert day["flag"] == da.FLAG_DATA_ERROR
    assert s["ma_wtd"] == pytest.approx(3.4)                      # only the six normal days


def test_scenario_f_missing_and_invalid_data_do_not_crash_or_mislead():
    tail = [dict(use=None, export=None),                           # consumption missing
            dict(energy=None),                                     # production missing
            dict(use=-5.0),                                        # invalid consumption
            dict(sy=3.4, kwp=0),                                   # invalid capacity
            dict(use=0.0)]                                         # zero consumption
    rows = history(tail)
    p = dashboard_data.build_payload(rows, cfg=CFG)["plants"][0]
    flags = [d["flag"] for d in p["days"][-5:]]
    assert flags[0] == da.FLAG_NO_CONSUMPTION                      # still usable, weight 1, no demand view
    assert p["days"][-5]["weight"] == 1.0
    assert flags[1] == da.FLAG_INVALID                             # missing production
    assert flags[3] == da.FLAG_INVALID                             # kWp 0
    assert p["days"][-4]["ma_wtd"] is not None                     # missing production not a zero
    assert p["days"][-1]["health"] in (da.HEALTHY, da.WATCH, da.WARNING, da.INSUFFICIENT)


def test_scenario_f_everything_missing_is_insufficient_not_healthy():
    rows = [day_row(i, energy=None, use=None, export=None) for i in range(10)]
    _, s = last_day(rows)
    assert s["health"] in (da.INSUFFICIENT, da.NOT_PRODUCING) and s["health"] != da.HEALTHY


def test_table_without_consumption_columns_behaves_like_the_original_average(tmp_path):
    """An old daily_plant_stats (no consumption columns) loads; every day weighs 1.0."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_plant_stats (date_utc TEXT, plant_id TEXT, plant_name TEXT, "
                 "kwp REAL, energy_kwh REAL, peak_power_kw REAL, specific_yield REAL, "
                 "data_quality TEXT)")
    for i in range(10):
        conn.execute("INSERT INTO daily_plant_stats VALUES (?,?,?,?,?,?,?,?)",
                     ((START + timedelta(days=i)).isoformat(), "P", "Plant", 100, 340, 50, 3.4, "full"))
    conn.commit()
    p = dashboard_data.build_payload(dashboard_data.load_rows(conn), cfg=CFG)["plants"][0]
    conn.close()
    last = p["days"][-1]
    assert last["weight"] == 1.0 and last["flag"] == da.FLAG_NO_CONSUMPTION
    assert last["ma_wtd"] == pytest.approx(last["ma_short"])
    assert p["summary"]["status"] == "good" and p["summary"]["health"] == da.HEALTHY


def test_original_average_and_legacy_status_are_unchanged_by_the_new_fields():
    day, s = last_day(history([dict(sy=2.5, use=300.0)] * 3))
    assert day["ma_short"] is not None and "ma_long" in day and s["status"] in (
        "good", "warning", "critical", "down", "nodata")


def test_compare_shows_both_averages():
    payload = dashboard_data.build_payload(history([dict(sy=2.5, use=300.0)] * 3), cfg=CFG)
    row = dashboard_data.compare(payload)[0]
    assert row["ma_wtd"] > row["ma_short"] and row["delta"] > 0
    assert row["diagnostic"] == da.FLAG_DEMAND_LIMITED


# ---- consumption capture: storage migration and rollup ---------------------------------------

def test_storage_adds_the_new_snapshot_columns_to_an_existing_db(tmp_path):
    path = tmp_path / "fleet.db"
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE poll_runs (id INTEGER PRIMARY KEY, ts_utc TEXT, success INTEGER, "
                      "plants_ok INTEGER, plants_total INTEGER, error_code TEXT, error_detail TEXT);"
                      "CREATE TABLE snapshots (id INTEGER PRIMARY KEY, run_id INTEGER, ts_utc TEXT, "
                      "plant_id TEXT, plant_name TEXT, active_power_kw REAL, day_energy_kwh REAL, "
                      "grid_power_kw REAL, inverter_states TEXT, alarms TEXT);")
    old.close()
    conn = storage.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
    conn.close()
    assert {"day_use_energy_kwh", "day_export_energy_kwh"} <= cols


def test_rollup_stores_the_days_consumption_and_export(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_DB_PATH", str(tmp_path / "fleet.db"))
    run = storage.start_run(datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc))
    for hour, use, exp in ((9, 100.0, 0.0), (12, 260.0, 1.5), (15, 255.0, 1.5)):   # 255 = reset glitch
        ts = datetime(2026, 10, 19, hour, 0, tzinfo=timezone.utc)
        storage.record_snapshots(run, {"NE=1": {"pv_power_kw": 10.0, "day_energy_kwh": 50.0,
                                                "grid_power_kw": -5.0, "day_use_energy_kwh": use,
                                                "day_export_energy_kwh": exp, "devices": []}},
                                 {"NE=1": "P1"}, ts)
    storage.finish_run(run, True, 1, 1)
    conn = storage.connect()
    c = rollup.day_counters(conn, datetime(2026, 10, 19, tzinfo=timezone.utc))
    conn.close()
    assert c == {"NE=1": {"consumption": 260.0, "export": 1.5}}


def test_rollup_migrates_an_old_daily_table(tmp_path):
    conn = sqlite3.connect(tmp_path / "x.db")
    conn.execute("CREATE TABLE daily_plant_stats (date_utc TEXT, plant_id TEXT)")
    rollup.migrate(conn)
    assert {"consumption_kwh", "export_kwh", "import_kwh"} <= {
        r[1] for r in conn.execute("PRAGMA table_info(daily_plant_stats)")}
    rollup.migrate(conn)                                           # idempotent
    conn.close()


def test_diagnose_reports_the_working_for_one_plant():
    rows = history([dict(sy=2.4, use=300.0)] * 3)
    dg = dashboard_data.diagnose(rows, "plant", last_days=4, cfg=CFG)
    assert [r["date"] for r in dg["rows"]][-1] == "2026-10-31" and len(dg["rows"]) == 4
    last = dg["rows"][-1]
    assert last["demand_limited"] and last["weight"] < 1 and last["reference"] == pytest.approx(500, abs=15)
    assert last["in_original"] and last["in_adjusted"] and last["balance"] == "ok"
    assert "x0.20" in dg["adjusted"] and dg["original"].endswith("2.971")
    with pytest.raises(LookupError):
        dashboard_data.diagnose(rows, "nope", cfg=CFG)
