"""
Tests for health_digest.py. Build a throwaway SQLite DB per scenario, then
evaluate at an injected `now`. 2026-10-19 is a Monday.

Run: .venv/bin/python -m pytest test_health_digest.py

Besides health_digest.py this file also covers heartbeat.decide() and the storage module's
write path. Every test builds a temporary fleet.db with build_db(), simulating a day of
polls for five identical 100 kWp plants (made-up ids P1-P5) under a half-sine power curve, and
then calls the code under test with a fixed `now`. No network, and the real data/fleet.db is
never touched (the storage test points FS_DB_PATH at a temporary file). Thresholds come from
the real health_config.yaml, so changing it can change these results.
"""

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import health_digest as hd
import storage

DAY = datetime(2026, 10, 19, tzinfo=timezone.utc)  # a Monday, so the weekday poll schedule applies
CFG = yaml.safe_load((Path(__file__).parent / "health_config.yaml").read_text())
PLANTS = {"plants": [{"id": f"P{i}", "name": f"Plant {i}", "kwp": 100} for i in range(1, 6)]}
# One inverter reporting normally: state 512 = Grid-connected (NBI Table 5-1). The shape matches
# what storage.record_snapshots writes into snapshots.inverter_states.
HEALTHY_INV = [{"id": 1, "state": "Grid-connected", "state_code": 512, "online": True, "power_kw": 1}]


def at(hh, mm=0):
    """The test day (DAY, UTC) at hh:mm."""
    return DAY.replace(hour=hh, minute=mm)


def stamp(dt):
    """Timestamp text in the storage format ("YYYY-MM-DDTHH:MM:SSZ")."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def power_at(kwp, t, factor):
    """Simulated plant power in kW at time t: a half-sine between 06:00 and 18:00 peaking at
    0.471 x kWp (which integrates to kWp x 3.6 kWh, i.e. 4.5 PSH x 0.80 efficiency), scaled by
    `factor` (1.0 = healthy, 0.0 = no output)."""
    h = t.hour + t.minute / 60
    if h <= 6 or h >= 18:
        return 0.0
    return round(kwp * 0.471 * math.sin(math.pi * (h - 6) / 12) * factor, 3)


def build_db(tmp_path, plant_cfg=None, start=(7, 0), end=(12, 0), step=30,
             factor=lambda pid, t: 1.0, inverters=lambda pid, t: HEALTHY_INV,
             alarms=lambda pid, t: [], reports=lambda pid, t: True,
             run_ok=lambda t: True, error_code="407"):
    """Poll every `step` minutes from `start` to `end` inclusive.

    Args (all optional; each callable gets the plant id and the poll time):
        plant_cfg: plants to simulate (default PLANTS).
        factor: output scaling per plant and time (see power_at).
        inverters, alarms: the inverter and alarm lists stored for that plant and poll.
        reports: False leaves the plant out of that poll's snapshots.
        run_ok: False records the poll as failed (no snapshots) with `error_code`.

    Returns: path of the new database. The stored day_energy counter is the trapezoid sum of the
    simulated power so far, grid power is a constant -1.0 kW, and the schema is storage.SCHEMA.
    """
    db = tmp_path / "fleet.db"
    conn = sqlite3.connect(db)
    conn.executescript(storage.SCHEMA)
    plants = (plant_cfg or PLANTS)["plants"]
    energy = {p["id"]: 0.0 for p in plants}
    t = at(*start)
    last = None
    while t <= at(*end):
        ok = run_ok(t)
        cur = conn.execute(
            "INSERT INTO poll_runs (ts_utc, success, plants_ok, plants_total, error_code) VALUES (?,?,?,?,?)",
            (stamp(t), 1 if ok else 0, len(plants) if ok else None, len(plants),
             None if ok else error_code),
        )
        if ok:
            for p in plants:
                pid = p["id"]
                f = factor(pid, t)
                if last is not None:
                    pw = power_at(p["kwp"], t, f)
                    pw0 = power_at(p["kwp"], last, factor(pid, last))
                    energy[pid] += (pw + pw0) / 2 * (step / 60)
                if not reports(pid, t):
                    continue
                conn.execute(
                    "INSERT INTO snapshots (run_id, ts_utc, plant_id, plant_name, active_power_kw, "
                    "day_energy_kwh, grid_power_kw, inverter_states, alarms) VALUES (?,?,?,?,?,?,?,?,?)",
                    (cur.lastrowid, stamp(t), pid, p["name"], power_at(p["kwp"], t, f),
                     round(energy[pid], 2), -1.0, json.dumps(inverters(pid, t)),
                     json.dumps(alarms(pid, t))),
                )
        last = t
        t += timedelta(minutes=step)
    conn.commit()
    conn.close()
    return db


def digest(db, now):
    """Run build_digest() over the database at `now`, through the same read-only connection
    the real command uses."""
    conn = storage.connect_readonly(db)
    try:
        return hd.build_digest(conn, now, CFG, PLANTS)
    finally:
        conn.close()


def plant(d, pid):
    """The entry for plant `pid` in a digest's plants list."""
    return next(p for p in d["plants"] if p["plant_id"] == pid)


def test_all_healthy(tmp_path):
    """A normal morning: every plant OK with no reasons, fleet OK, energy produced, and actual
    energy close to the expected curve (ratio within 0.15 of 1.0)."""
    d = digest(build_db(tmp_path), at(12))
    assert d["data_stale"] is False
    assert d["fleet"]["status"] == "OK"
    assert d["fleet"]["plants_ok"] == 5
    assert all(p["status"] == "OK" and p["reasons"] == [] for p in d["plants"])
    assert d["fleet"]["total_energy_today_kwh"] > 0
    assert plant(d, "P1")["performance_ratio_vs_expected"] == pytest.approx(1.0, abs=0.15)


def test_zero_output_at_midday_is_action(tmp_path):
    """One plant stops producing at 10:00 while the others run: it is ACTION ("zero output")
    and raises the fleet to ACTION."""
    db = build_db(tmp_path, factor=lambda pid, t: 0.0 if pid == "P3" and t >= at(10) else 1.0)
    d = digest(db, at(12))
    p3 = plant(d, "P3")
    assert p3["status"] == "ACTION"
    assert any("zero output" in x for x in p3["reasons"])
    assert d["fleet"]["status"] == "ACTION"
    assert d["fleet"]["plants_action"] == 1


def test_inverter_fault_is_action(tmp_path):
    """One of two inverters in fault state 768 makes the plant ACTION, counted as 1 of 2."""
    bad = [{"id": 1, "state": "Shutdown: on fault", "state_code": 768, "online": True, "power_kw": 0},
           HEALTHY_INV[0]]
    db = build_db(tmp_path, inverters=lambda pid, t: bad if pid == "P2" else HEALTHY_INV)
    p2 = plant(digest(db, at(12)), "P2")
    assert p2["status"] == "ACTION"
    assert p2["inverters"]["fault"] == 1
    assert "inverter fault: 1 of 2" in p2["reasons"]


def test_null_inverter_state_is_watch(tmp_path):
    """An inverter that reports neither state nor online flag is WATCH ("null_state"), not ACTION."""
    null_inv = [{"id": 1, "state": None, "state_code": None, "online": None, "power_kw": None},
                HEALTHY_INV[0]]
    db = build_db(tmp_path, inverters=lambda pid, t: null_inv if pid == "P2" else HEALTHY_INV)
    p2 = plant(digest(db, at(12)), "P2")
    assert p2["status"] == "WATCH"
    assert p2["inverters"]["null_state"] == 1


def test_fleet_wide_cloud_never_escalates_to_action(tmp_path):
    """Every plant at 40 % output (cloud): weather_suspected is set, no plant is ACTION, and
    the plants carry a "fleet-wide low output" note."""
    db = build_db(tmp_path, end=(13, 0), factor=lambda pid, t: 0.4)
    d = digest(db, at(13))
    assert d["fleet"]["weather_suspected"] is True
    assert d["fleet"]["plants_action"] == 0
    assert all(p["status"] != "ACTION" for p in d["plants"])
    assert any("fleet-wide low output" in n for p in d["plants"] for n in p["notes"])


def test_stale_data_marks_everything_unknown(tmp_path):
    """The last poll was at 10:00 but it is 12:00: the poller is stale, so the fleet and every
    plant are UNKNOWN rather than judged on old data."""
    db = build_db(tmp_path, end=(10, 0))
    d = digest(db, at(12))
    assert d["data_stale"] is True
    assert d["fleet"]["status"] == "UNKNOWN"
    assert all(p["status"] == "UNKNOWN" for p in d["plants"])


def test_recorded_407_failures_flag_poller_not_plants(tmp_path):
    """Polls fail with code 407 after 10:30: the digest reports the poller (last error 407, 3
    recent failures) and marks the fleet UNKNOWN, with no plant blamed (no ACTION)."""
    db = build_db(tmp_path, end=(12, 0), run_ok=lambda t: t <= at(10, 30))
    d = digest(db, at(12, 5))
    assert d["data_stale"] is True
    assert d["poller"]["last_error_code"] == "407"
    assert d["poller"]["recent_failures"] == 3
    assert d["fleet"]["status"] == "UNKNOWN"
    assert d["fleet"]["plants_action"] == 0


def test_early_morning_does_not_evaluate_yield_ratios(tmp_path):
    """At 08:30 a plant at 30 % output is still OK and no performance ratio is reported, as
    ratios are not computed before 09:00."""
    db = build_db(tmp_path, end=(8, 30),
                  factor=lambda pid, t: 0.3 if pid == "P5" else 1.0)
    d = digest(db, at(8, 30))
    assert all(p["performance_ratio_vs_expected"] is None for p in d["plants"])
    assert plant(d, "P5")["status"] == "OK"


def test_plant_missing_from_latest_poll_is_watch(tmp_path):
    """A plant absent from every poll after 10:00 is WATCH ("no data for ... min") and its
    last good snapshot is 120 minutes old at 12:00."""
    db = build_db(tmp_path, reports=lambda pid, t: not (pid == "P4" and t > at(10)))
    p4 = plant(digest(db, at(12)), "P4")
    assert p4["status"] == "WATCH"
    assert any("no data for" in x for x in p4["reasons"])
    assert p4["last_good_snapshot_age_min"] == 120


def test_soft_underperformance_needs_two_evaluations(tmp_path):
    """A plant at 50 % all day is WATCH ("of fleet median"): the condition held at the earlier
    evaluation too."""
    # chronically low from the start -> held at the prior evaluation too
    low = build_db(tmp_path, factor=lambda pid, t: 0.5 if pid == "P5" else 1.0)
    p5 = plant(digest(low, at(12)), "P5")
    assert p5["status"] == "WATCH"
    assert any("of fleet median" in x for x in p5["reasons"])


def test_soft_underperformance_first_sighting_is_only_a_note(tmp_path):
    """A plant that drops to 30 % only from 10:30 is below the fleet-relative threshold at
    12:00 but still OK, with an "awaiting second evaluation" note, because the earlier
    evaluation (10:00) was fine."""
    # Degrades from 10:30: fine at the prior evaluation (10:00), low at 12:00.
    db = build_db(tmp_path, factor=lambda pid, t: 0.3 if pid == "P5" and t >= at(10, 30) else 1.0)
    p5 = plant(digest(db, at(12)), "P5")
    assert p5["fleet_relative"] < CFG["fleet_relative_watch"]
    assert p5["status"] == "OK"
    assert any("awaiting second evaluation" in n for n in p5["notes"])


def test_critical_alarm_is_action_minor_is_watch(tmp_path):
    """Alarm level 1 (Critical) makes a plant ACTION and level 3 (Minor) makes it WATCH; the
    alarm severity text is carried into the output."""
    crit = [{"alarmName": "Grid overvoltage", "lev": 1, "raiseTime": int(at(9).timestamp() * 1000)}]
    minor = [{"alarmName": "String low yield", "lev": 3, "raiseTime": int(at(9).timestamp() * 1000)}]
    db = build_db(tmp_path, alarms=lambda pid, t: crit if pid == "P1" else minor if pid == "P2" else [])
    d = digest(db, at(12))
    assert plant(d, "P1")["status"] == "ACTION"
    assert plant(d, "P2")["status"] == "WATCH"
    assert plant(d, "P1")["alarms"][0]["severity"] == "Critical"


def test_outside_window_only_comms_faults_alarms(tmp_path):
    """At 17:30, after the evaluation window has closed, every plant's inverter reads offline
    in standby. The offline and zero-output checks no longer apply, so no plant is ACTION and the
    fleet stays OK."""
    # 17:30: offline inverters and zero output are not evaluated any more
    off = [{"id": 1, "state": "Standby: no irradiation", "state_code": 40960, "online": False, "power_kw": 0}]
    db = build_db(tmp_path, end=(17, 30), inverters=lambda pid, t: off)
    d = digest(db, at(17, 30))
    assert d["fleet"]["plants_action"] == 0
    assert d["fleet"]["status"] == "OK"


def test_weekend_after_last_poll_is_not_stale(tmp_path):
    """Hourly Saturday polls to 16:00, evaluated at 18:00: poller_state is not stale, because
    staleness is measured from the last scheduled poll."""
    # Saturday polling stops at 16:00; the 18:00 digest must not cry wolf.
    sat = datetime(2026, 10, 17, tzinfo=timezone.utc)
    db = tmp_path / "fleet.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(storage.SCHEMA)
    for h in range(8, 17):
        conn.execute("INSERT INTO poll_runs (ts_utc, success, plants_ok, plants_total) VALUES (?,1,5,5)",
                     (stamp(sat.replace(hour=h)),))
    conn.commit()
    runs = [dict(r) for r in conn.execute("SELECT id, ts_utc, success, error_code FROM poll_runs ORDER BY ts_utc DESC")]
    conn.close()
    state = hd.poller_state(runs, sat.replace(hour=18), CFG)
    assert state["data_stale"] is False


def test_missing_db_reports_stale_without_crashing():
    """build_digest with no database (conn=None) gives a stale poller and an UNKNOWN fleet."""
    d = hd.build_digest(None, at(12), CFG, PLANTS)
    assert d["data_stale"] is True
    assert d["fleet"]["status"] == "UNKNOWN"


# ── heartbeat debounce / recovery ────────────────────────────────────

def test_heartbeat_alerts_once_per_hour_then_recovers():
    """heartbeat.decide(): first alert at once, silent for the next 15 minutes, repeated after
    an hour, one recovery message when healthy again, then quiet."""
    import heartbeat as hb

    bad = {"data_stale": True, "all_failed": False, "stale_reason": "last successful poll X",
           "last_success_utc": "2026-10-19T10:00:00Z", "last_error_code": "407"}
    good = dict(bad, data_stale=False, stale_reason=None)

    msg, st = hb.decide(bad, {}, at(12))
    assert msg and "407" in msg
    msg2, st2 = hb.decide(bad, st, at(12, 15))
    assert msg2 is None and st2 == st                      # debounced
    msg3, st3 = hb.decide(bad, st, at(13, 1))
    assert msg3 is not None                                 # hourly re-alert
    msg4, st4 = hb.decide(good, st3, at(13, 30))
    assert "recovered" in msg4 and st4 == {}
    assert hb.decide(good, st4, at(13, 45))[0] is None      # quiet when healthy


# ── storage ──────────────────────────────────────────────────────────

def test_storage_records_runs_failures_and_never_raises(tmp_path, monkeypatch):
    """storage write path: a successful run with one snapshot row (grid -0.5 kW stored as
    given), a failed run classified as TIMEOUT, readable back through the read-only connection;
    and with an unusable database path every write function returns quietly."""
    import requests

    monkeypatch.setenv("FS_DB_PATH", str(tmp_path / "s.db"))
    run = storage.start_run()
    storage.record_snapshots(run, {"P1": {"pv_power_kw": 1.0, "day_energy_kwh": 2.0, "grid_power_kw": -0.5,
                                          "devices": [dict(category="pv", devId=1, devName="i", online=True,
                                                           inverter_state="Grid-connected",
                                                           inverter_state_code=512, power_kw=1.0)],
                                          "active_alarms": []}}, {"P1": "Plant 1"})
    storage.finish_run(run, True, 1, 1)
    bad = storage.start_run()
    code, detail = storage.classify_error(requests.exceptions.ConnectTimeout("t"))
    storage.finish_run(bad, False, error_code=code, error_detail=detail)

    conn = storage.connect_readonly()
    assert [x["success"] for x in conn.execute("SELECT success FROM poll_runs ORDER BY id")] == [1, 0]
    assert conn.execute("SELECT error_code FROM poll_runs WHERE id=?", (bad,)).fetchone()[0] == "TIMEOUT"
    assert conn.execute("SELECT grid_power_kw FROM snapshots").fetchone()[0] == -0.5
    conn.close()

    # an unwritable path must be logged, not raised
    monkeypatch.setenv("FS_DB_PATH", "/proc/nope/x.db")
    assert storage.start_run() is None
    storage.record_snapshots(None, {}, {})
    storage.finish_run(None, True)


def test_offline_plants_do_not_drag_down_the_median(tmp_path):
    """Two of five plants with zero output must not lower the fleet median: a healthy plant
    still reads about 1.0 of it, stays OK, and the zero plants are ACTION."""
    # Two of five plants produce nothing; the healthy three must still read ~1.0.
    db = build_db(tmp_path, factor=lambda pid, t: 0.0 if pid in ("P4", "P5") else 1.0,
                  inverters=lambda pid, t: [dict(HEALTHY_INV[0], state_code=40960, online=False)]
                  if pid in ("P4", "P5") else HEALTHY_INV)
    d = digest(db, at(12))
    assert plant(d, "P1")["fleet_relative"] == pytest.approx(1.0, abs=0.05)
    assert plant(d, "P4")["status"] == "ACTION"
    assert plant(d, "P1")["status"] == "OK"


def test_end_of_day_zero_energy_plant_is_action(tmp_path):
    """The end-of-day rule: at 18:00 a plant with no energy all day while the fleet produced is
    ACTION ("no energy produced today"), even though its standby inverter evaded the live checks."""
    # P5 produced nothing all day (and its inverter reads "standby" so the live
    # offline check, which stops at 17:00, never fired); fleet produced normally.
    sb = [dict(HEALTHY_INV[0], state_code=40960, online=False)]
    db = build_db(tmp_path, end=(18, 0), start=(7, 0),
                  factor=lambda pid, t: 0.0 if pid == "P5" else 1.0,
                  inverters=lambda pid, t: sb if pid == "P5" else HEALTHY_INV)
    d = digest(db, at(18, 0))
    p5 = plant(d, "P5")
    assert p5["status"] == "ACTION"
    assert any("no energy produced today" in r for r in p5["reasons"])
    assert plant(d, "P1")["status"] == "OK"


def test_end_of_day_rule_silent_on_a_dark_fleet_and_inside_window(tmp_path):
    """The end-of-day rule does not fire when the whole fleet is dark (nobody singled out), nor
    at 16:30 (inside the evaluation window)."""
    # Fleet-wide cloud: everyone near zero, nobody is singled out.
    db = build_db(tmp_path, end=(18, 0), factor=lambda pid, t: 0.01)
    d = digest(db, at(18, 0))
    assert not any("no energy produced" in r for p in d["plants"] for r in p["reasons"])
    # Inside the window the rule does not apply (live checks handle it).
    inside = tmp_path / "inside"
    inside.mkdir()
    db2 = build_db(inside, end=(16, 30), factor=lambda pid, t: 0.0 if pid == "P5" else 1.0)
    d2 = digest(db2, at(16, 30))
    assert not any("no energy produced" in r for r in plant(d2, "P5")["reasons"])
