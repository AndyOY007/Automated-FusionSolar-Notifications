"""
Tests for the performance dashboard: dashboard_data (moving averages), dashboard_build (static
page) and dashboard_app (FastAPI). Uses a synthetic daily_plant_stats table; no network.

Run: .venv/bin/python -m pytest test_dashboard.py
"""

import json
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import benchmark
import dashboard_build
import dashboard_data
import rollup

START = date(2026, 10, 1)


def make_db(path, plants=None, days=40):
    """daily_plant_stats for 2026-10-01 onwards. Plant A yields 3.0 every day except day 10 (a
    0.1 down day) and day 11 (3.0 but 'poor' quality). Plant B yields 2.0 and has no row on
    day 5. Plant C appears only on the last 5 days."""
    conn = sqlite3.connect(path)
    conn.executescript(rollup.SCHEMA)
    rows = []
    for i in range(days):
        d = (START + timedelta(days=i)).isoformat()
        a = 0.1 if i == 10 else 3.0
        rows.append((d, "A", "Plant A", 100, a * 100, 50, a, 1.0, 24, 24, "poor" if i == 11 else "full"))
        if i != 5:
            rows.append((d, "B", "Plant B", 50, 100, 20, 2.0, 1.0, 24, 24, "full"))
        if i >= days - 5:
            rows.append((d, "C", "Plant <C>", 10, 30, 5, 3.0, 1.0, 24, 24, "partial"))
    conn.executemany(
        "INSERT INTO daily_plant_stats (date_utc, plant_id, plant_name, kwp, energy_kwh, "
        "peak_power_kw, specific_yield, fleet_relative, snapshots_count, expected_polls, "
        "data_quality) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return path


def payload_for(path):
    conn = sqlite3.connect(path)
    try:
        return dashboard_data.build_payload(dashboard_data.load_rows(conn))
    finally:
        conn.close()


def plant(payload, pid):
    return next(p for p in payload["plants"] if p["id"] == pid)


def test_down_and_poor_days_are_not_counted(tmp_path):
    p = plant(payload_for(make_db(tmp_path / "f.db")), "A")
    by = {d["date"]: d for d in p["days"]}
    assert by["2026-10-11"]["counted"] is False and by["2026-10-11"]["sy"] == 0.1   # down day
    assert by["2026-10-12"]["counted"] is False and by["2026-10-12"]["sy"] == 3.0   # poor quality
    assert by["2026-10-05"]["counted"] is True
    # the 7-day average on 10-14 only has 3.0 days in it, so the dip does not drag it down
    assert by["2026-10-14"]["ma_short"] == 3.0


def test_moving_average_needs_minimum_days(tmp_path):
    p = plant(payload_for(make_db(tmp_path / "f.db")), "A")
    by = {d["date"]: d for d in p["days"]}
    assert by["2026-10-01"]["ma_short"] is None       # 1 counted day < MIN_DAYS_SHORT
    assert by["2026-10-03"]["ma_short"] == 3.0        # 3 days reached
    assert by["2026-10-06"]["ma_long"] is None        # 6 days < MIN_DAYS_LONG (7)
    assert by["2026-10-07"]["ma_long"] == 3.0


def test_gap_day_is_a_gap_not_a_zero(tmp_path):
    p = plant(payload_for(make_db(tmp_path / "f.db")), "B")
    day5 = next(d for d in p["days"] if d["date"] == "2026-10-06")
    assert day5["sy"] is None and day5["counted"] is False
    assert day5["ma_short"] == 2.0                    # mean of the other days in the window


def test_every_plant_shares_one_calendar_axis(tmp_path):
    payload = payload_for(make_db(tmp_path / "f.db"))
    lengths = {len(p["days"]) for p in payload["plants"]}
    assert lengths == {40} and len(payload["fleet"]) == 40
    assert payload["date_min"] == "2026-10-01" and payload["date_max"] == "2026-11-09"


def test_benchmark_follows_month(tmp_path):
    p = plant(payload_for(make_db(tmp_path / "f.db")), "A")
    by = {d["date"]: d for d in p["days"]}
    assert by["2026-10-15"]["bench"] == benchmark.yield_per_kwp(10)
    assert by["2026-11-05"]["bench"] == benchmark.yield_per_kwp(11)


def test_fleet_median_ignores_uncounted_plants(tmp_path):
    payload = payload_for(make_db(tmp_path / "f.db"))
    f = {d["date"]: d for d in payload["fleet"]}
    assert f["2026-10-03"]["median"] == 2.5           # A 3.0, B 2.0
    assert f["2026-10-11"]["median"] == 2.0           # A is down: only B counts


def test_summary_status(tmp_path):
    payload = payload_for(make_db(tmp_path / "f.db"))
    sa, sb = plant(payload, "A")["summary"], plant(payload, "B")["summary"]
    assert sa["status"] == "good"                     # 3.0 vs 3.2 Nov benchmark = 94 %
    assert sb["status"] == "warning"                  # 2.0 vs 3.2 = 62 %
    assert sa["as_of"] == "2026-11-09"
    assert dashboard_data.summarise([])["status"] == "nodata"


def test_plant_that_stopped_producing_is_down_not_stale(tmp_path):
    """A plant that was fine, then died, must not keep its old 'on track' average."""
    db = make_db(tmp_path / "f.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE daily_plant_stats SET specific_yield = 0.0 "
                 "WHERE plant_id = 'B' AND date_utc >= '2026-11-01'")
    conn.commit(); conn.close()
    s = plant(payload_for(db), "B")["summary"]
    assert s["status"] == "down" and s["ma_short"] is None and s["as_of"] == "2026-11-09"
    assert plant(payload_for(db), "A")["summary"]["status"] == "good"


def test_slice_keeps_moving_averages_from_full_history(tmp_path):
    payload = payload_for(make_db(tmp_path / "f.db"))
    s = dashboard_data.slice_payload(payload, ["B"], "2026-10-20", "2026-10-25")
    assert [p["id"] for p in s["plants"]] == ["B"]
    assert len(s["plants"][0]["days"]) == 6 and len(s["fleet"]) == 6
    assert s["plants"][0]["days"][0]["ma_long"] == 2.0   # would be None if recomputed on 6 days
    assert {p["id"] for p in s["all_plants"]} == {"A", "B", "C"}
    assert s["date_min"] == "2026-10-20"


def test_empty_and_missing_table(tmp_path):
    conn = sqlite3.connect(tmp_path / "empty.db")
    assert dashboard_data.load_rows(conn) == []       # no table at all
    payload = dashboard_data.build_payload([])
    assert payload["plants"] == [] and payload["date_max"] is None
    assert dashboard_data.slice_payload(payload)["plants"] == []


def test_static_build_embeds_and_escapes(tmp_path):
    db = make_db(tmp_path / "f.db")
    out = tmp_path / "site"
    dashboard_build.build(out, db)
    html = (out / "index.html").read_text()
    assert "/*__EMBEDDED_DATA__*/null" not in html
    assert "Plant \\u003cC>" in html and "Plant <C>" not in html     # '<' escaped in the JSON
    assert (out / "vendor" / "chart.umd.min.js").stat().st_size > 100_000
    assert not list(out.glob("*.tmp"))
    # the embedded JSON parses back to the same payload
    marker = "const EMBEDDED = "
    blob = html[html.index(marker) + len(marker): html.index(";\n", html.index(marker))]
    assert len(json.loads(blob)["plants"]) == 3


def test_page_without_data_keeps_placeholder():
    assert "/*__EMBEDDED_DATA__*/null" in dashboard_build.render_html(None)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_DB_PATH", str(make_db(tmp_path / "f.db")))
    import dashboard_app
    return TestClient(dashboard_app.app)


def test_api_filters(client):
    r = client.get("/api/data")
    assert r.status_code == 200 and len(r.json()["plants"]) == 3
    r = client.get("/api/data", params={"plants": "A,B", "from": "2026-10-20", "to": "2026-10-22"})
    j = r.json()
    assert [p["id"] for p in j["plants"]] == ["A", "B"] and len(j["plants"][0]["days"]) == 3
    j = client.get("/api/data", params={"days": 7}).json()
    assert len(j["plants"][0]["days"]) == 7 and j["date_max"] == "2026-11-09"
    # an explicit range wins over days
    j = client.get("/api/data", params={"days": 7, "from": "2026-10-01", "to": "2026-10-03"}).json()
    assert len(j["plants"][0]["days"]) == 3


def test_api_rejects_bad_input(client):
    assert client.get("/api/data", params={"from": "yesterday"}).status_code == 400
    assert client.get("/api/data", params={"from": "2026-10-05", "to": "2026-10-01"}).status_code == 400
    assert client.get("/api/data", params={"days": 0}).status_code == 422


def test_api_health_page_and_asset(client):
    assert client.get("/api/health").json() == {"ok": True, "plants": 3, "date_max": "2026-11-09"}
    assert "Plant performance" in client.get("/").text
    assert client.get("/vendor/chart.umd.min.js").status_code == 200


def test_api_without_database(tmp_path, monkeypatch):
    monkeypatch.setenv("FS_DB_PATH", str(tmp_path / "nope.db"))
    import dashboard_app
    r = TestClient(dashboard_app.app).get("/api/data")
    assert r.status_code == 503 and "Database not found" in r.json()["detail"]
