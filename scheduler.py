#!/usr/bin/env python3
"""
Scheduled FusionSolar fleet reporting -> Telegram.

Two report types run on independent schedules:

  1. REAL-TIME SNAPSHOT (run_report_job)
     Weekdays: every 30 minutes
     Weekends: every hour
     Sends current PV production, grid flow, load, device status, alarms.

  2. DAILY LLM ANALYSIS (run_llm_report_job)
     Every day at 20:00 UTC
     Fetches today's accumulated energy data, computes analytics in Python,
     feeds a pre-computed structured summary to a local LLM (Qwen2.5-1.5B),
     and sends a plain-English daily performance report to Telegram.
     Falls back to a template report if LLM inference fails.

Edit SCHEDULE_CONFIG (real-time) or LLM_SCHEDULE_CONFIG (daily analysis)
at the top of this file to change any timing. Nothing else needs to change.

Usage:
    python scheduler.py                  # runs forever (Ctrl+C to stop)
    python scheduler.py --run-once       # fires real-time job once, exits
    python scheduler.py --run-llm-once   # fires LLM daily report once, exits
"""

# Role in the project (a comment, not part of the docstring above, which argparse prints as
# the --help description). This is the poller: the long-running service (systemd on the Pi)
# and the only process that calls the Huawei Northbound API on a schedule. Besides the two
# Telegram reports described above it does two more things the docstring does not list:
#   - every run_report_job() also records the poll in the SQLite store (storage.py): a
#     poll_runs row per attempt and a snapshots row per plant, which health_digest.py and
#     heartbeat.py read later;
#   - a daily job at 03:15 UTC prunes that store (storage.purge_old, 90 days).
# All schedule times are UTC, which equals Africa/Accra (no daylight saving). Credentials come
# from the environment / .env beside this file. Each job catches the errors it expects and logs
# them, so one failed run does not stop the process; the next trigger tries again.
# health_config.yaml's poll_schedule mirrors SCHEDULE_CONFIG and must be changed with it.

import argparse
import html
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

import storage
from client import FusionSolarAPIError, build_client_from_env
from telegram_notify import build_notifier_from_env, format_fleet_snapshot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("scheduler")
logging.getLogger("apscheduler").setLevel(logging.WARNING)


# =====================================================================
# REAL-TIME SNAPSHOT SCHEDULE
# Fires run_report_job() on each rule's cadence (UTC). The default fires Mon-Fri every
# 30 minutes from 07:00 to 18:30 and Sat/Sun hourly from 08:00 to 16:00.
# Fires run_report_job() on each rule's cadence.
# day_of_week: mon-fri, sat,sun, * etc.
# hour: "*" = all hours, "6-18" = 6am to 6pm only
# minute: "*/30" = every 30 min, "0" = on the hour
# =====================================================================
SCHEDULE_CONFIG = [
    {
        "name": "weekday_every_30min",
        "day_of_week": "mon-fri",
        "hour": "7-18",
        "minute": "*/30",
    },
    {
        "name": "weekend_hourly",
        "day_of_week": "sat,sun",
        "hour": "8-16",
        "minute": "0",
    },
]

# =====================================================================
# DAILY LLM ANALYSIS SCHEDULE
# Fires run_llm_report_job() once per day.
# Default: every day at 20:00 UTC (8pm -- sun has set in Ghana,
# so the day's generation figures are complete).
# =====================================================================
LLM_SCHEDULE_CONFIG = {
    "name": "daily_llm_analysis",
    "day_of_week": "*",
    "hour": "20",
    "minute": "0",
}

# Path to the venv Python -- used to launch llm_report.py as a subprocess.
# The subprocess must use the same venv that has llama-cpp-python installed.
_THIS_DIR = Path(__file__).parent
VENV_PYTHON = str(_THIS_DIR / ".venv" / "bin" / "python")
LLM_SCRIPT  = str(_THIS_DIR / "llm_report.py")

# How long to wait for LLM inference before giving up (seconds).
# 180s = 3 minutes. Qwen2.5-1.5B at ~3-6 tok/s for 250 tokens = ~45-85s.
LLM_TIMEOUT_SECONDS = 180

# Alarm lookback for the real-time snapshot reports
ALARM_LOOKBACK_HOURS = 24
# =====================================================================
# END SCHEDULE CONFIG
# =====================================================================


def load_dotenv_if_present():
    """Load KEY=VALUE lines from the .env file beside this script into os.environ (real
    environment variables win; blanks, # lines and surrounding quotes handled; missing file
    is fine). Called from main() before any job runs."""
    from pathlib import Path
    env_path = Path(__file__).with_name(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ─────────────────────────────────────────────────────────────────────
# Job 1: real-time snapshot (existing)
# ─────────────────────────────────────────────────────────────────────

def run_report_job() -> None:
    """Fetch fleet snapshot, send to Telegram. Any failure is caught and
    logged -- the scheduler keeps running and retries on the next tick.

    The poll itself is recorded in the SQLite store: a poll_runs row is opened first and closed
    with success or a storage.classify_error() code. The recorded success covers the Huawei
    read only; a Telegram failure afterwards is logged but not stored. Only the expected
    exception types are caught (missing env, FusionSolarAPIError, requests errors); anything
    else propagates to APScheduler and leaves the run row at success=0 with no error code.
    """
    import requests.exceptions

    started_at = datetime.now(timezone.utc)
    logger.info("Running scheduled fleet report...")

    # Open the poll_runs row first, so even a failure below leaves a trace. run_id is None if
    # storage failed; the storage functions then do nothing and the poll carries on.
    run_id = storage.start_run(started_at)

    # Stage 1: credentials. Missing variables are recorded as the CONFIG error.
    try:
        client  = build_client_from_env()
        notifier = build_notifier_from_env()
    except KeyError as exc:
        logger.error("Missing environment variable %s -- check your .env file.", exc)
        storage.finish_run(run_id, False, error_code="CONFIG", error_detail=f"missing env {exc}")
        return

    # Stage 2: the Huawei read -- login (cached token if valid), plant list, then one batched
    # fleet snapshot. Each failure type closes the run row with its error code and returns.
    try:
        client.login()
        all_plants    = client.get_all_plants()
        station_codes = [p["plantCode"] for p in all_plants]
        plant_names   = {p["plantCode"]: p["plantName"] for p in all_plants}
        snapshots     = client.get_fleet_snapshot(
            station_codes, alarm_lookback_hours=ALARM_LOOKBACK_HOURS
        )
    except FusionSolarAPIError as exc:
        logger.error("Fleet snapshot failed (API error %s): %s", exc.fail_code, exc.message)
        storage.finish_run(run_id, False, error_code=storage.classify_error(exc)[0],
                           error_detail=storage.classify_error(exc)[1])
        return
    except requests.exceptions.ConnectionError as exc:
        logger.warning("Fleet snapshot failed -- network unreachable (transient). "
                       "Will retry at next scheduled run. Detail: %s", exc)
        storage.finish_run(run_id, False, error_code=storage.classify_error(exc)[0],
                           error_detail=storage.classify_error(exc)[1])
        return
    except requests.exceptions.Timeout as exc:
        logger.warning("Fleet snapshot failed -- request timed out. "
                       "Will retry at next scheduled run.")
        storage.finish_run(run_id, False, error_code="TIMEOUT", error_detail=str(exc)[:300])
        return
    except requests.exceptions.RequestException as exc:
        logger.error("Fleet snapshot failed -- unexpected network error: %s", exc)
        storage.finish_run(run_id, False, error_code=storage.classify_error(exc)[0],
                           error_detail=storage.classify_error(exc)[1])
        return

    # Stage 3: persist (one snapshots row per plant), mark the run successful, then report.
    # plants_ok is the number of plants in the result, not the number with live data.
    storage.record_snapshots(run_id, snapshots, plant_names, started_at)
    storage.finish_run(run_id, True, plants_ok=len(snapshots), plants_total=len(station_codes))

    message = format_fleet_snapshot(snapshots, plant_names)
    ok = notifier.send_message(message)

    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
    if ok:
        logger.info("Report sent successfully (%.1fs).", elapsed)
    else:
        logger.error("Report generated but Telegram send failed (%.1fs).", elapsed)


# ─────────────────────────────────────────────────────────────────────
# Job 2: daily LLM analysis (new)
# ─────────────────────────────────────────────────────────────────────

# Plain-English labels for the flags set in daily_summary.py; an unknown flag is shown with its
# underscores replaced by spaces.
FLAG_LABELS = {
    "plant_offline": "offline",
    "zero_generation": "no generation",
    "severe_underperformance": "severely under target",
    "moderate_underperformance": "under target",
    "high_grid_import": "high grid import",
    "no_consumption_data": "no consumption data",
}


def _peak_text(pk) -> str:
    """"328.7 kW at 11:00" for a {kw, time_utc} peak; "n/a" when there is no reading."""
    pk = pk or {}
    if pk.get("kw") is None:
        return "n/a"
    return f"{pk['kw']:.1f} kW at {(pk.get('time_utc') or '')[11:16]}"


def _peak_source_note(summary: dict) -> str:
    """One-line footer saying where the peak figures came from, added to every daily report
    (LLM or template) in code so the model cannot omit or reword it.

    "history" = FusionSolar's stored 5-minute device data (the true peak at that resolution);
    "polled"  = our own 30-minute/hourly polls (approximate, can miss a spike), used when the
    history call failed; anything else = no source recorded."""
    source = (summary.get("fleet_total") or {}).get("peak_source")
    if source == "history":
        return "Peaks: FusionSolar 5-minute history (actual)"
    if source == "polled":
        return ("Peaks: our own polls (approximate, may miss spikes) -- "
                "FusionSolar history was unavailable")
    return "Peaks: source unknown"


def _fallback_template_report(summary: dict) -> str:
    """
    Telegram (HTML) template report; also the report sent when LLM inference fails or times out.
    Always sends *something* at 8pm even if the model crashes or OOMs.

    Layout: a fleet block (energy vs expected, peak solar, peak load), a one-line status count,
    then one short block per plant -- plants needing attention first, healthy ones after.
    Plant names are HTML-escaped. Times are UTC. Uses the same dict as the LLM prompt.

    Args:
        summary: the dict from daily_summary.build_daily_summary().

    Returns: the report text, HTML-formatted (<b>, <i>) for parse_mode="HTML".
    """
    esc = html.escape
    date   = summary.get("date", "today")
    fleet  = summary.get("fleet_total", {})
    plants = summary.get("plants", [])

    gen = fleet.get("generation_kwh", 0) or 0
    exp = fleet.get("expected_kwh", 0) or 0
    pct = f" ({gen / exp * 100:.0f}% of target)" if exp else ""

    bad  = [p for p in plants if p.get("flags")]
    good = [p for p in plants if not p.get("flags")]

    lines = [
        f"\U0001F4CA <b>Daily Energy Report</b> \u2014 {esc(str(date))}",
        "",
        "<b>FLEET</b>",
        f"\u2600\uFE0F Generated: <b>{gen:,.1f}</b> / {exp:,.1f} kWh{pct}",
        f"\u26A1 Peak solar: <b>{_peak_text(fleet.get('peak_pv'))}</b>",
        f"\U0001F3ED Peak load: <b>{_peak_text(fleet.get('peak_load'))}</b>",
        "",
        f"\u2705 {len(good)} OK   \u26A0\uFE0F {len(bad)} need attention",
    ]

    def plant_block(p: dict) -> list:
        g = p.get("generation_kwh")
        dev = p.get("deviation_pct")
        icon = "\u26A0\uFE0F" if p.get("flags") else "\u2705"
        head = f"{icon} <b>{esc(str(p['name']))}</b>"
        energy = f"{g:,.1f} kWh" if g is not None else "no data"
        if dev is not None:
            energy += f" ({dev:+.0f}%)"
        block = [head, f"    {energy}"]
        block.append(
            f"    \u2600\uFE0F {_peak_text(p.get('peak_pv'))}  \u00B7  "
            f"\U0001F3ED {_peak_text(p.get('peak_load'))}"
        )
        if p.get("flags"):
            labels = [FLAG_LABELS.get(f, f.replace("_", " ")) for f in p["flags"]]
            block.append(f"    <i>{esc(', '.join(labels))}</i>")
        return block

    for title, group in (("NEEDS ATTENTION", bad), ("RUNNING WELL", good)):
        if group:
            lines += ["", f"<b>{title}</b>"]
            for p in group:
                lines += [""] + plant_block(p)

    lines += ["", "<i>Times in UTC. Template report (LLM unavailable).</i>"]
    return "\n".join(lines)


def run_llm_report_job() -> None:
    """
    Daily 8pm job:
      1. Fetch today's energy data + compute analytics (Python, deterministic)
      2. Launch llm_report.py as a subprocess, pipe the summary JSON to it
      3. Read the generated report from stdout
      4. Fall back to template if inference fails or times out
      5. Send whichever report to Telegram

    Unlike run_report_job() this job does not touch the SQLite store. The model runs in a
    separate process (llm_report.py, with the venv's Python) so its memory is freed on exit and
    a crash cannot take the scheduler down; any failure of that process, a timeout or a
    missing script falls back to the template. A failure fetching the summary ends the job
    without sending anything.
    """
    import requests.exceptions
    from daily_summary import build_daily_summary

    started_at = datetime.now(timezone.utc)
    logger.info("Running daily LLM analysis report...")

    try:
        client   = build_client_from_env()
        notifier = build_notifier_from_env()
    except KeyError as exc:
        logger.error("Missing environment variable %s -- check your .env file.", exc)
        return

    # ── Step 1: build deterministic summary (no LLM involved yet) ────
    try:
        client.login()
        summary = build_daily_summary(client)
    except FusionSolarAPIError as exc:
        logger.error("Daily summary fetch failed (API error %s): %s", exc.fail_code, exc.message)
        return
    except requests.exceptions.ConnectionError as exc:
        logger.warning("Daily summary fetch failed -- network unreachable: %s", exc)
        return
    except requests.exceptions.RequestException as exc:
        logger.error("Daily summary fetch failed -- network error: %s", exc)
        return

    summary_json = json.dumps(summary)

    # ── Step 2: run LLM inference in an isolated subprocess ───────────
    report_text = None
    used_fallback = False

    if not os.path.exists(LLM_SCRIPT):
        logger.warning("llm_report.py not found at %s -- using fallback template.", LLM_SCRIPT)
        used_fallback = True
    else:
        try:
            logger.info("Launching LLM subprocess (timeout=%ds)...", LLM_TIMEOUT_SECONDS)
            result = subprocess.run(
                [VENV_PYTHON, LLM_SCRIPT],
                input=summary_json,
                capture_output=True,
                text=True,
                timeout=LLM_TIMEOUT_SECONDS,
            )
            if result.returncode == 0 and result.stdout.strip():
                report_text = result.stdout.strip()
                logger.info("LLM inference succeeded.")
                if result.stderr.strip():
                    # llm_report.py logs to stderr -- show it at DEBUG level
                    for line in result.stderr.strip().splitlines():
                        logger.debug("  [llm] %s", line)
            else:
                logger.error(
                    "LLM subprocess exited with code %d. stderr:\n%s",
                    result.returncode,
                    result.stderr[:500],
                )
                used_fallback = True

        except subprocess.TimeoutExpired:
            logger.error(
                "LLM inference timed out after %ds -- using fallback template.",
                LLM_TIMEOUT_SECONDS,
            )
            used_fallback = True
        except FileNotFoundError:
            logger.error(
                "Python binary not found at %s. "
                "Make sure the venv is set up: python3 -m venv .venv && "
                ".venv/bin/pip install -r requirements.txt",
                VENV_PYTHON,
            )
            used_fallback = True

    if used_fallback or not report_text:
        report_text = _fallback_template_report(summary)

    # Always say where the peaks came from (added here, not by the model).
    report_text = f"{report_text}\n{_peak_source_note(summary)}"

    # ── Step 3: send to Telegram ──────────────────────────────────────
    # The text is plain, but it is sent with parse_mode="HTML" (the original comment on this
    # line said "plain text, no HTML"). A "<" or "&" in the model's reply or in a plant name
    # is therefore read as markup and can make Telegram reject the whole message.
    ok = notifier.send_message(report_text, parse_mode="HTML")

    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
    if ok:
        logger.info("Daily LLM report sent successfully (%.1fs, fallback=%s).",
                    elapsed, used_fallback)
    else:
        logger.error("Daily LLM report generated but Telegram send failed (%.1fs).", elapsed)


# ─────────────────────────────────────────────────────────────────────
# Scheduler wiring
# ─────────────────────────────────────────────────────────────────────

def build_scheduler() -> BlockingScheduler:
    """Create the APScheduler instance (UTC) with every job registered, but not started.

    Jobs: one cron job per SCHEDULE_CONFIG rule (run_report_job), storage retention daily at
    03:15, and the daily LLM report from LLM_SCHEDULE_CONFIG. Job ids are the rule names."""
    scheduler = BlockingScheduler(timezone="UTC")

    # Real-time snapshot jobs
    for rule in SCHEDULE_CONFIG:
        trigger = CronTrigger(
            day_of_week=rule["day_of_week"],
            hour=rule["hour"],
            minute=rule["minute"],
            timezone="UTC",
        )
        scheduler.add_job(run_report_job, trigger, id=rule["name"], name=rule["name"])
        logger.info(
            "Scheduled rule '%s': day_of_week=%s hour=%s minute=%s",
            rule["name"], rule["day_of_week"], rule["hour"], rule["minute"],
        )

    # Daily storage retention (90 days)
    scheduler.add_job(
        storage.purge_old,
        CronTrigger(hour=3, minute=15, timezone="UTC"),
        id="storage_retention", name="storage_retention",
    )

    # Daily LLM analysis job
    llm_rule = LLM_SCHEDULE_CONFIG
    llm_trigger = CronTrigger(
        day_of_week=llm_rule["day_of_week"],
        hour=llm_rule["hour"],
        minute=llm_rule["minute"],
        timezone="UTC",
    )
    scheduler.add_job(
        run_llm_report_job, llm_trigger,
        id=llm_rule["name"], name=llm_rule["name"],
    )
    logger.info(
        "Scheduled rule '%s': day_of_week=%s hour=%s minute=%s",
        llm_rule["name"], llm_rule["day_of_week"], llm_rule["hour"], llm_rule["minute"],
    )

    return scheduler


def main() -> int:
    """Parse arguments and either run one job and exit (--run-once, --run-llm-once) or start
    the blocking scheduler, which runs until interrupted.

    Returns: 0. A job error never changes the exit code: jobs catch and log their own."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-once",
        action="store_true",
        help="Fire the real-time snapshot job immediately once, then exit.",
    )
    parser.add_argument(
        "--run-llm-once",
        action="store_true",
        help="Fire the daily LLM analysis job immediately once, then exit. "
             "Useful for testing the LLM pipeline end-to-end.",
    )
    args = parser.parse_args()

    load_dotenv_if_present()

    if args.run_once:
        run_report_job()
        return 0

    if args.run_llm_once:
        run_llm_report_job()
        return 0

    scheduler = build_scheduler()
    logger.info("Scheduler starting. Press Ctrl+C to stop.")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
