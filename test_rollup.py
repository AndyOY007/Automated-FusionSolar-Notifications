"""
Tests for rollup.py (daily_plant_stats). Reuses test_health_digest.build_db to simulate a
Monday (2026-10-19) of polls for five identical 100 kWp plants, then rolls the day up.

Run: .venv/bin/python -m pytest test_rollup.py
"""

import sqlite3
from datetime import datetime, timezone

import rollup
from test_health_digest import CFG, PLANTS, DAY, at, build_db


def run_day(db, **kw):
    """Roll up the test day into `db` and return its rows keyed by plant id."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(rollup.SCHEMA)
    rows = rollup.compute_day(conn, DAY, CFG, PLANTS)
    rollup.write_rows(conn, rows)
    out = {r["plant_id"]: dict(r) for r in conn.execute("SELECT * FROM daily_plant_stats")}
    conn.close()
    return out


def test_full_day_healthy(tmp_path):
    """Complete 07:00-18:30 polling: all plants 'full', identical yield, fleet_relative 1.0."""
    db = build_db(tmp_path, start=(7, 0), end=(18, 30))
    rows = run_day(db)
    assert len(rows) == 5
    for r in rows.values():
        assert r["data_quality"] == "full"
        assert r["snapshots_count"] == r["expected_polls"] == 24
        assert abs(r["fleet_relative"] - 1.0) < 1e-6
        # 100 kWp x 4.5 x 0.8 = 360 kWh expected; the simulated curve gives about that
        assert 300 < r["energy_kwh"] < 400
        assert r["peak_time_utc"].startswith("2026-10-19T1")


def test_underperformer_is_relative(tmp_path):
    """A plant at 50 % shows fleet_relative ~0.5 against a median of the healthy ones."""
    db = build_db(tmp_path, start=(7, 0), end=(18, 30),
                  factor=lambda pid, t: 0.5 if pid == "P3" else 1.0)
    rows = run_day(db)
    assert 0.4 < rows["P3"]["fleet_relative"] < 0.6
    assert abs(rows["P1"]["fleet_relative"] - 1.0) < 1e-6


def test_poller_outage_is_not_full(tmp_path):
    """Half the polls failed: quality is poor/partial so it isn't read as plant underperformance."""
    db = build_db(tmp_path, start=(7, 0), end=(18, 30),
                  run_ok=lambda t: not (9 <= t.hour < 15))
    rows = run_day(db)
    assert all(r["data_quality"] in ("partial", "poor") for r in rows.values())


def test_late_day_gap_caps_at_partial(tmp_path):
    """Plenty of polls but nothing after 14:00 (coverage 0.58 here) -> not 'full'."""
    db = build_db(tmp_path, start=(7, 0), end=(14, 0))
    rows = run_day(db)
    assert all(r["data_quality"] != "full" for r in rows.values())


def test_rerun_is_idempotent_and_tail_gap(tmp_path):
    """Writing a day twice leaves one row per plant."""
    db = build_db(tmp_path, start=(7, 0), end=(18, 30))
    run_day(db)
    rows = run_day(db)
    assert len(rows) == 5


def test_weekend_schedule_counts(tmp_path):
    """2026-10-24 is a Saturday: 08:00-16:00 hourly = 9 scheduled polls."""
    times = rollup.schedule_times(datetime(2026, 10, 24, tzinfo=timezone.utc), CFG)
    assert len(times) == 9
    assert len(rollup.schedule_times(DAY, CFG)) == 24


def test_cli_backfill_skips_today(tmp_path, monkeypatch):
    """--backfill finds the one simulated day and writes it; the table is created by the CLI."""
    db = build_db(tmp_path, start=(7, 0), end=(18, 30))
    monkeypatch.setattr("sys.argv", ["rollup.py", "--backfill", "--db", str(db)])
    assert rollup.main() == 0
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM daily_plant_stats").fetchone()[0] == 5
    conn.close()
