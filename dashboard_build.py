"""
Static performance dashboard: writes a self-contained folder (index.html + vendor/chart.js)
with the moving-average data embedded, ready to serve with any web server.

    python dashboard_build.py                     # writes ./site
    python dashboard_build.py --out /srv/fusionsolar/dashboard

Run nightly after the rollup (deploy/fusionsolar-dashboard-build.timer). The page filters by
plant and date range in the browser from the embedded data; it needs no backend and no
internet (Chart.js is vendored in web/vendor). Serve it LAN-only, e.g.
    python -m http.server 8081 --bind 0.0.0.0 --directory /srv/fusionsolar/dashboard
(deploy/fusionsolar-dashboard-static.service does exactly that).

Reads fleet.db read-only (storage.connect_readonly); never writes to it. The output folder is
replaced atomically per file, so a browser never sees a half-written page.

Role in the project: presentation only. The numbers come from dashboard_data.py, shared with
the live FastAPI version (dashboard_app.py).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from pathlib import Path

import dashboard_data
import storage

logger = logging.getLogger("dashboard_build")

HERE = Path(__file__).parent
WEB = HERE / "web"
PLACEHOLDER = "/*__EMBEDDED_DATA__*/null"


def render_html(payload: dict | None) -> str:
    """The page with `payload` embedded as JSON, or untouched (null: the page then fetches
    /api/data) when payload is None. '<' and the JS line separators are escaped so the data
    cannot close the script tag or break the string."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    if PLACEHOLDER not in html:
        raise RuntimeError("web/index.html lost its embedded-data placeholder")
    if payload is None:
        return html
    data = (json.dumps(payload, separators=(",", ":"))
            .replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    return html.replace(PLACEHOLDER, data)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def build(out_dir: Path, db_path: Path | None = None) -> dict:
    """Write the static site into out_dir (created if missing) and return the payload used.

    An empty or missing daily_plant_stats table still produces a page, which says no data yet.
    Raises sqlite3.OperationalError if the database file does not exist."""
    conn = storage.connect_readonly(db_path)
    try:
        payload = dashboard_data.build_payload(dashboard_data.load_rows(conn))
    finally:
        conn.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "vendor").mkdir(exist_ok=True)
    shutil.copyfile(WEB / "vendor" / "chart.umd.min.js", out_dir / "vendor" / "chart.umd.min.js")
    _atomic_write(out_dir / "index.html", render_html(payload))
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(HERE / "site"), help="output folder (default ./site)")
    ap.add_argument("--db", help="database file (default: storage.get_db_path())")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
    try:
        payload = build(Path(args.out), Path(args.db) if args.db else None)
    except Exception as exc:   # e.g. database missing: a clear message and a non-zero exit
        logger.error("Dashboard build failed: %s", exc)
        return 1
    logger.info("Wrote %s/index.html (%d plants, %s to %s)", args.out, len(payload["plants"]),
                payload["date_min"], payload["date_max"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
