"""
Live performance dashboard: a small FastAPI app over fleet.db with plant and date-range filters.

    .venv/bin/uvicorn dashboard_app:app --host 0.0.0.0 --port 8080

(deploy/fusionsolar-dashboard.service runs it.) Serves the same page as the static build, but
the page asks this app for data on every filter change instead of carrying it embedded.

    GET /                  the page
    GET /vendor/...        the vendored Chart.js
    GET /api/data          {plants: [...], fleet: [...], all_plants: [...], ...}
        plants=ID,ID       only these plants (default: all)
        from=YYYY-MM-DD    first day, inclusive
        to=YYYY-MM-DD      last day, inclusive
        days=N             the last N days of data (ignored when from or to is given)
    GET /api/health        {"ok": true, "plants": n, "date_max": ...}

Read-only: every request opens fleet.db with storage.connect_readonly, so a bug here cannot
change the poller's data. There is NO authentication: run it on the LAN only (see
deploy/fusionsolar-dashboard.service) and never forward the port to the internet.

Moving averages are computed over the full history and then sliced (dashboard_data), so any
range shows correct values from its first day.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

import dashboard_data
import dashboard_build
import storage

HERE = Path(__file__).parent
app = FastAPI(title="FusionSolar performance dashboard", docs_url=None, redoc_url=None)
app.mount("/vendor", StaticFiles(directory=HERE / "web" / "vendor"), name="vendor")


def _payload() -> dict:
    """The full payload from a fresh read-only connection. 503 if the database is missing."""
    try:
        conn = storage.connect_readonly()
    except sqlite3.OperationalError:
        raise HTTPException(503, "Database not found: the poller has not created fleet.db yet")
    try:
        return dashboard_data.build_payload(dashboard_data.load_rows(conn))
    finally:
        conn.close()


def _iso(value: Optional[str], name: str) -> Optional[str]:
    """Validate a YYYY-MM-DD query value (None passes through); 400 on anything else."""
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(400, f"{name} must be YYYY-MM-DD")


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return dashboard_build.render_html(None)


@app.get("/api/data")
def data(
    plants: Optional[str] = Query(None, description="comma-separated plant ids"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = None,
    days: Optional[int] = Query(None, ge=1, le=3650),
) -> dict:
    start, end = _iso(from_, "from"), _iso(to, "to")
    if start and end and start > end:
        raise HTTPException(400, "from must not be after to")
    payload = _payload()
    if days and not start and not end and payload["date_max"]:
        start = (date.fromisoformat(payload["date_max"]) - timedelta(days=days - 1)).isoformat()
    ids = [p for p in (plants or "").split(",") if p]
    return dashboard_data.slice_payload(payload, ids or None, start, end)


@app.get("/api/health")
def health() -> dict:
    payload = _payload()
    return {"ok": True, "plants": len(payload["plants"]), "date_max": payload["date_max"]}
