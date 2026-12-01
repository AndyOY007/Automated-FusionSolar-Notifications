# Performance dashboard

Charts of each plant's daily yield (kWh per kWp) with 7-day and 30-day moving averages, the
month's benchmark (`benchmark.py`) and the fleet median. Two versions share one page
(`web/index.html`) and one calculation (`dashboard_data.py`):

| | Static | Live |
|---|---|---|
| Port | 8081 | 8080 |
| Data | embedded, rebuilt nightly at 00:45 UTC | read from `fleet.db` on every request |
| Filters | plant + date range, in the browser | plant + date range, via `/api/data` |
| Needs | nothing but a file server | fastapi + uvicorn in the venv |

Both read the `daily_plant_stats` table that `rollup.py` fills at 00:30 UTC. Neither writes to
`fleet.db`. The page has no login: both services are limited by systemd to private (LAN)
addresses. Do not forward the ports to the internet.

## What counts toward an average

A day counts if its data quality is `full` or `partial` and its yield is at least 10 % of that
month's benchmark. Down days are drawn as hollow dots and left out, so one outage does not drag
the 7-day line down for a week. An average needs at least 3 counted days (7-day) or 7 (30-day),
otherwise the line has a gap. A plant with no 7-day average on its last day although it produced
earlier is shown as **Not producing**, never with a stale old average.

Status in the summary table (7-day average vs that day's benchmark): On track >= 85 %,
Below target 60-85 %, Well below < 60 %.

## Install on the Pi

Run these one block at a time, from the project folder:

```
cd /home/translight-iot/Automated-FusionSolar-Notifications
```
```
git pull
```
```
.venv/bin/pip install -r requirements.txt
```
```
sudo mkdir -p /srv/fusionsolar/dashboard
```
```
sudo chown translight-iot /srv/fusionsolar/dashboard
```
```
.venv/bin/python dashboard_build.py --out /srv/fusionsolar/dashboard
```
```
sudo cp deploy/fusionsolar-rollup.service deploy/fusionsolar-rollup.timer deploy/fusionsolar-dashboard-build.service deploy/fusionsolar-dashboard-build.timer deploy/fusionsolar-dashboard-static.service deploy/fusionsolar-dashboard.service /etc/systemd/system/
```
```
sudo systemctl daemon-reload
```
```
sudo systemctl enable --now fusionsolar-rollup.timer fusionsolar-dashboard-build.timer fusionsolar-dashboard-static.service fusionsolar-dashboard.service
```

The rollup timer (00:30 UTC) is what adds each new day to the data; without it both pages
stop at the last backfilled day, even though the build timer keeps running. Check that
`systemctl list-timers 'fusionsolar-*'` lists both `fusionsolar-rollup.timer` and
`fusionsolar-dashboard-build.timer`.

Open `http://<pi-address>:8081` (static) or `http://<pi-address>:8080` (live) from a device on
the same network. Find the Pi's address with `hostname -I`.

If the chart is empty or short, the rollup table has few days. Fill it from the stored polls
(the last 90 days) with:

```
.venv/bin/python rollup.py --backfill
```

The **static** page (8081) only updates when it is rebuilt, so rebuild it after a backfill or
the page stays empty until 00:45 UTC. Then hard-refresh the browser (Cmd/Ctrl+Shift+R). The
live page (8080) reads the database on every request and needs no rebuild.

```
.venv/bin/python dashboard_build.py --out /srv/fusionsolar/dashboard
```

## Bookmarkable views

`?plant=<plantCode>&days=30` (`days=0` is all history) or `?from=2026-10-01&to=2026-10-31`.

## API (live version)

`GET /api/data?plants=ID,ID&from=YYYY-MM-DD&to=YYYY-MM-DD&days=N`, `GET /api/health`.
Moving averages are computed over the full history and then sliced, so any range shows correct
values from its first day.

## Checking it works

```
systemctl status fusionsolar-dashboard fusionsolar-dashboard-static --no-pager
```
```
curl -s http://localhost:8080/api/health
```
```
systemctl list-timers 'fusionsolar-dashboard*'
```

## Files

`dashboard_data.py` (calculation), `dashboard_build.py` (static page), `dashboard_app.py`
(FastAPI), `web/index.html` (the page), `web/vendor/chart.umd.min.js` (Chart.js 4.4.1, vendored so
the page works without internet), `test_dashboard.py`, `deploy/fusionsolar-dashboard*.{service,timer}`.
