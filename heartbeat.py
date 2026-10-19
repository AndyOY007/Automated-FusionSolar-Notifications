#!/usr/bin/env python3
"""
Independent poller watchdog (phase 2). No LLM, no Hermes, no FusionSolar.

Reads poll_runs (read-only) and alerts through the existing Telegram bot if
the poller has gone quiet or its last N polls failed. Alerts at most once per
hour per condition, and sends a recovery message when the poller returns.
Run every 15 minutes (systemd timer or cron).

Usage:
    python heartbeat.py [--db PATH] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import health_digest as hd
import storage

logger = logging.getLogger("heartbeat")

HERE = Path(__file__).parent
ALERT_INTERVAL = timedelta(hours=1)


def state_path() -> Path:
    return storage.get_db_path().with_name("heartbeat_state.json")


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state))
    except OSError:
        logger.exception("could not save heartbeat state")


def decide(poller: dict, state: dict, now: datetime) -> tuple:
    """Return (message or None, new_state). Pure, so it can be tested."""
    condition = None
    if poller["all_failed"]:
        condition = "failures"
    elif poller["data_stale"]:
        condition = "stale"

    prev = state.get("condition")
    last_alert = state.get("last_alert")
    last_alert_dt = hd.parse_ts(last_alert) if last_alert else None

    if condition is None:
        if prev:
            msg = (f"✅ FusionSolar poller recovered. Last successful poll: "
                   f"{poller['last_success_utc']} UTC.")
            return msg, {}
        return None, {}

    due = prev != condition or last_alert_dt is None or (now - last_alert_dt) >= ALERT_INTERVAL
    if not due:
        return None, state

    err = poller["last_error_code"] or "none recorded"
    if condition == "failures":
        what = "the last polls all failed"
    else:
        what = poller["stale_reason"] or "no recent successful poll"
    msg = (f"🚨 FusionSolar poller problem: {what}. Last error code: {err}. "
           f"Last success: {poller['last_success_utc'] or 'never'} UTC.")
    return msg, {"condition": condition, "last_alert": hd.iso(now)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db")
    parser.add_argument("--now", help="ISO timestamp (tests).")
    parser.add_argument("--dry-run", action="store_true", help="Print instead of sending.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

    now = hd.parse_ts(args.now) if args.now else datetime.now(timezone.utc).replace(microsecond=0)
    cfg = hd.load_yaml(HERE / "health_config.yaml")

    try:
        conn = storage.connect_readonly(Path(args.db) if args.db else None)
        try:
            runs = hd.load_runs(conn, now)
        finally:
            conn.close()
        poller = hd.poller_state(runs, now, cfg)
    except Exception as exc:  # DB missing/unreadable: the poller never wrote
        logger.error("cannot read database: %s", exc)
        poller = {"data_stale": True, "all_failed": False, "stale_reason": "database unreadable",
                  "last_success_utc": None, "recent_failures": 0, "last_error_code": "NO_DB"}

    path = state_path()
    message, new_state = decide(poller, load_state(path), now)
    if message is None:
        return 0

    if args.dry_run:
        print(message)
        return 0

    for line in (HERE / ".env",):  # same tiny dotenv loader as the other entry points
        if line.exists():
            for raw in line.read_text().splitlines():
                raw = raw.strip()
                if raw and not raw.startswith("#") and "=" in raw:
                    k, _, v = raw.partition("=")
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    from telegram_notify import build_notifier_from_env

    try:
        ok = build_notifier_from_env().send_message(message, parse_mode="HTML")
    except KeyError as exc:
        logger.error("missing env %s", exc)
        return 1
    if ok:
        save_state(path, new_state)  # only debounce once the alert actually went out
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
