# Phase 2 Spec: Hermes Agent Health Digest for FusionSolar Fleet Monitoring

Audience: coding agent working in the repo `AndyOY007/Automated-FusionSolar-Notifications`, deployed on `tsl-server` (Raspberry Pi 4, user `translight-iot`, project at `~/Automated-FusionSolar-Notifications`, systemd service).

## 1. Goal

Every 2 hours during daylight, Nous Research's Hermes Agent runs a health script, reads its JSON output, and sends a short Telegram message summarising what each plant has done since midnight and whether the fleet is healthy. The summary must be accurate, low-noise, and must never cause additional load on the Huawei NBI API.

## 2. Hard constraints (read first)

1. **The existing poller is the only component allowed to call the FusionSolar NBI API** (`sg5.fusionsolar.huawei.com`). Hermes, the health script and any new code must never log in to FusionSolar or call NBI. The system already suffers HTTP 407 rate limiting and `USER_MUST_RELOGIN` session invalidation, and a second login path will make this worse.
2. **The LLM narrates; it does not compute.** All numbers, thresholds and status decisions (OK / WATCH / ACTION) come from deterministic Python in `health_digest.py`. The prompt instructs Hermes to quote values from the JSON only.
3. **FusionSolar credentials must not be in Hermes's environment.** Only the poller service reads them. Hermes's `.env` contains only its model provider key and Telegram settings.
4. **Do not break the existing system.** Existing Telegram notifications, APScheduler jobs, `daily_summary.py`, `llm_report.py` (Qwen2.5-1.5B local pipeline) and `healthcheck.py` keep working. Changes to `client.py` and `scheduler.py` are limited to writing snapshots.
5. **Preserve system constants:** Ghana PSH = 4.5 h, efficiency factor = 0.80. Preserve the corrected grid power sign convention already in the code; do not re-derive it. Inspect the existing code and reuse it.
6. Timezone is Africa/Accra (UTC+0, no DST). Store timestamps in UTC ISO-8601; since local equals UTC, "since midnight" means since 00:00 UTC.

## 3. Architecture

```
FusionSolar NBI --> [existing poller: client.py + scheduler.py] --> SQLite (new)
                                                                      |
                                           health_digest.py (new, read-only on DB)
                                                                      |
                              Hermes cron job (every 2h, 08:00-18:00) reads JSON
                                                                      |
                                                              Telegram (new bot)

Separate no-LLM heartbeat (every 15 min) alerts if the poller itself is silent.
```

## 4. Step 0: Discovery (do this before writing code)

Read `client.py`, `scheduler.py`, `telegram_notify.py`, `daily_summary.py`, `healthcheck.py` and `mock_logic_test.py`. Report back in a short note, before implementation:

- What per-plant and per-inverter data the poller already fetches each cycle, and its exact field names and units (active power, day energy, inverter running state including the null-state case, alarms, grid power).
- Where the sign-convention correction for grid power lives.
- The polling interval, jitter and retry structure, and where a poll "run" begins and ends.
- Whether any persistence already exists (files, DB). Reuse it if so.
- The plant list with installed kWp for each plant (Furniture Depot 50, Rocksters Taifa 100, CSIR 10, CSIR Main Admin 20, GFZA 120, Arizona Ice 20, and the others). Put this in a config file, not hard-coded in logic.

Do not guess field names. If something the spec needs is not fetched today, say so and propose the smallest addition. Any new API call must be batched into existing requests and must not increase request frequency.

## 5. Task 1: Persist every poll to SQLite

Create `storage.py` using the stdlib `sqlite3`, DB path configurable via env `FS_DB_PATH` (default `~/Automated-FusionSolar-Notifications/data/fleet.db`). Enable WAL mode so the digest script can read while the poller writes.

Schema:

```sql
CREATE TABLE IF NOT EXISTS poll_runs (
  id INTEGER PRIMARY KEY,
  ts_utc TEXT NOT NULL,
  success INTEGER NOT NULL,          -- 1 = full success, 0 = failed
  plants_ok INTEGER,
  plants_total INTEGER,
  error_code TEXT,                   -- e.g. 407, USER_MUST_RELOGIN, DNS, TIMEOUT
  error_detail TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY,
  run_id INTEGER REFERENCES poll_runs(id),
  ts_utc TEXT NOT NULL,
  plant_id TEXT NOT NULL,
  plant_name TEXT NOT NULL,
  active_power_kw REAL,
  day_energy_kwh REAL,
  grid_power_kw REAL,                -- after existing sign-convention correction
  inverter_states TEXT,              -- JSON list: [{"id":..,"state":..|null,"power_kw":..}]
  alarms TEXT                        -- JSON list of active alarms
);
CREATE INDEX IF NOT EXISTS idx_snap_plant_ts ON snapshots(plant_id, ts_utc);
```

Hook it into the existing poll cycle: open a `poll_runs` row at the start, write snapshots for each plant fetched, and close the run with success/failure and the error code. Failed polls must be recorded (that is how stale data and poller failure are distinguished from plant failure). Writes must never raise into the poller; wrap them so a storage error is logged and the poll continues. Add retention: delete snapshots older than 90 days, run daily.

Acceptance: after a few poll cycles the tables fill; killing the network produces `poll_runs` rows with `success=0` and the correct error_code; the existing Telegram flows are unchanged.

## 6. Task 2: `health_digest.py` (deterministic health engine)

CLI:

```
python health_digest.py --since-midnight [--now <ISO>] [--db <path>] [--pretty]
```

`--now` exists so tests can inject the time. The script is read-only on the DB, makes no network calls, and prints exactly one JSON document to stdout (logs go to stderr). Exit code 0 even when plants are unhealthy; non-zero only if the script itself fails.

Per plant compute:

- `energy_today_kwh`: latest `day_energy_kwh` today (fall back to integrating `active_power_kw` over snapshots if the field is missing or resets).
- `peak_power_kw` and `peak_time`.
- `specific_yield_kwh_per_kwp` = energy_today / installed kWp.
- `expected_kwh_to_now`: expected energy so far using a daylight shape (half-sine between 06:00 and 18:00) scaled so the full-day expected total is `kWp * 4.5 * 0.80`, integrated up to now.
- `performance_ratio_vs_expected` = actual / expected_to_now (only evaluated after 09:00, otherwise null).
- `fleet_relative`: plant specific yield divided by the median specific yield across plants that are reporting. This is the primary cloud-robust underperformance signal.
- `inverters`: counts of running, offline, fault, and null-state.
- `alarms`: active alarm list (name, severity, since).
- `last_good_snapshot_age_min`.

Status rules per plant (thresholds in a `health_config.yaml`, with defaults below):

- **ACTION**: daylight (08:00-17:00) and active power ~0 for 2 or more consecutive snapshots while the fleet median is producing; any inverter in fault state; a critical or major alarm active; all inverters offline.
- **WATCH**: `fleet_relative` < 0.75; `performance_ratio_vs_expected` < 0.60 after 10:00 and not explained by fleet-wide low output; any inverter offline or null-state; stale plant data (> 45 min) while other plants are fresh; minor alarm.
- **OK** otherwise.
- Persistence rule: WATCH from soft conditions (the yield-ratio ones) must hold on 2 consecutive evaluations (2-hourly), so evaluate against the previous 2h window of snapshots in the same run rather than keeping state elsewhere. Hard conditions (fault, all-offline) escalate immediately.
- If the fleet as a whole is below expected (fleet median performance ratio < 0.5), set `fleet.weather_suspected=true` and downgrade soft-condition plant flags to WATCH-only with note "fleet-wide low output".
- Outside 08:00-17:00 local, do not evaluate soft yield conditions, only comms, faults and alarms.

Fleet level: `data_stale` is true if the latest successful poll is older than 30 min, or the last 3 runs all failed. When `data_stale` is true, plant health is reported as `UNKNOWN`, not judged, and the failure `error_code` from `poll_runs` is included.

Output schema:

```json
{
  "generated_at_utc": "2026-10-19T10:00:00Z",
  "window": {"from_utc": "...", "to_utc": "..."},
  "data_stale": false,
  "poller": {"last_success_utc": "...", "recent_failures": 0, "last_error_code": null},
  "fleet": {
    "status": "OK|WATCH|ACTION|UNKNOWN",
    "total_energy_today_kwh": 0.0,
    "fleet_specific_yield_kwh_per_kwp": 0.0,
    "median_specific_yield": 0.0,
    "weather_suspected": false,
    "plants_ok": 0, "plants_watch": 0, "plants_action": 0
  },
  "plants": [
    {
      "plant_id": "", "name": "", "kwp": 0,
      "status": "OK|WATCH|ACTION|UNKNOWN",
      "reasons": ["..."],
      "energy_today_kwh": 0.0, "peak_power_kw": 0.0, "peak_time_utc": "",
      "specific_yield": 0.0, "fleet_relative": 0.0,
      "performance_ratio_vs_expected": null,
      "inverters": {"running": 0, "offline": 0, "fault": 0, "null_state": 0},
      "alarms": [],
      "last_good_snapshot_age_min": 0
    }
  ]
}
```

Reasons must be short machine-written strings with the evidence embedded (for example `"offline inverters: 2 of 4"`, `"yield 0.58 of fleet median"`), so the LLM can quote them without inventing anything.

Extend `mock_logic_test.py` (or add `test_health_digest.py` using pytest) with fixtures covering: all healthy; one plant with zero output at midday; one inverter fault; null inverter state; fleet-wide cloud (all plants at ~40%) where nothing escalates to ACTION; stale data (last success 2h ago); recorded poll failures with 407; early morning (before 09:00) where yield ratios are not evaluated; a plant missing from the latest poll. All must pass, with injected `--now`.

## 7. Task 3: Poller heartbeat (no LLM)

Create `heartbeat.py` that reads `poll_runs` and, if there has been no successful poll in the last 30 minutes during 06:00-18:00 (or 3 consecutive failures), sends a Telegram alert through the existing `telegram_notify.py`, including the last error code. Debounce so it alerts at most once per hour per condition, with a recovery message when the poller returns. Run it via a systemd timer or APScheduler job every 15 minutes, not through Hermes. This is the independent watchdog; it must not depend on an LLM or on Hermes being up.

## 8. Task 4: Install and configure Hermes Agent on tsl-server

1. Verify the OS is 64-bit (`uname -m` = `aarch64`). If it is 32-bit, stop and report instead of working around it.
2. Install using the official install script from the NousResearch/hermes-agent repo and follow the official docs at hermes-agent.nousresearch.com/docs (Quickstart, Telegram setup, Cron Scheduling). Where this spec and the docs disagree on flags or env var names, the docs win; note the difference in your report.
3. Run `hermes setup` and choose a hosted model provider with reliable tool-calling. Do not use the local Qwen2.5-1.5B for Hermes. Put the provider API key in `~/.hermes/.env`, `chmod 600`.
4. Create a **new** Telegram bot via BotFather (separate from the existing notifications bot) and configure it in `~/.hermes/.env`, restricting access to Andy's numeric Telegram user ID (ask Andy for the token and ID; never commit them or print them in logs).
5. Install the gateway as a service: `hermes gateway setup`, `hermes gateway install`, `hermes gateway start`, then confirm with `hermes cron status` and `hermes doctor`.
6. Restrict Hermes's tools to what the job needs (see `hermes tools`): terminal execution scoped to running the health script, no browsing, no file writes outside `~/.hermes`. If scoping the terminal tool to one command is not supported, document this limitation clearly and tell Andy.
7. Confirm the Hermes environment contains no FusionSolar credentials and that the DB is opened read-only by `health_digest.py` (use `file:...?mode=ro` URI).

## 9. Task 5: Create the Hermes cron job

Schedule: 08:00 to 18:00 inclusive, every 2 hours, local time (UTC+0). Verify that Hermes's cron uses the system timezone and that the system timezone is `Africa/Accra` or UTC; if the timezone is ambiguous, set it explicitly in the Hermes config per its docs.

```
hermes cron create "0 8-18/2 * * *" "<PROMPT BELOW>" --deliver telegram
```

Prompt (cron sessions are fresh with no memory, so it must be self-contained):

```
Run: python ~/Automated-FusionSolar-Notifications/health_digest.py --since-midnight
Read the JSON output only. Do not call any external API, browse, or log in to anything.
Write one Telegram message for a solar O&M manager.
1) First line: fleet status (OK / WATCH / ACTION / UNKNOWN), total kWh so far today, and fleet specific yield in kWh/kWp.
2) Then, only for plants that are WATCH, ACTION or UNKNOWN: plant name, what is wrong (quote the "reasons" from the JSON), and the single most useful first check on site or in the portal.
3) One line on notable intraday pattern (peak time, dips) only if it is visible in the JSON.
Rules: quote only numbers present in the JSON; never invent or estimate values. If data_stale is true, say the data collector is unhealthy, give the last error code, and do not judge plant performance. If weather_suspected is true, say output is low fleet-wide and likely weather-related. If everything is OK, reply in under 60 words. Plain text, no tables, no markdown headers.
```

Use Python from the project's virtualenv if the system Python lacks dependencies (e.g. `~/Automated-FusionSolar-Notifications/.venv/bin/python`); verify the path and substitute it in the prompt.

## 10. Task 6: Verification

1. Run unit tests and show they pass.
2. Run `health_digest.py --pretty` against real DB data and sanity-check the numbers against FusionSolar totals Andy provides.
3. Trigger `hermes cron run <job_id>`, confirm a Telegram message arrives only in Andy's chat, and review the stored output under `~/.hermes/cron/output/<job_id>/`.
4. Failure drill: temporarily point the DB at a fixture containing an offline inverter and a stale-data fixture; confirm the message escalates correctly and that the stale case does not blame plants.
5. Confirm the poller's API request rate is unchanged after the change (compare request counts per hour in logs before and after).
6. Reboot test: reboot `tsl-server` and confirm both the poller service and the Hermes gateway come back on their own.

## 11. Deliverables

- `storage.py`, `health_digest.py`, `heartbeat.py`, `health_config.yaml`, `plants.yaml` (id, name, kWp), tests, and minimal changes to `client.py` / `scheduler.py`.
- systemd unit/timer files if new ones are needed, with `Restart=always` on long-running services.
- A `docs/phase2-hermes.md` runbook: architecture, how to change the schedule (`hermes cron edit <job_id> --schedule ...`), how to pause (`hermes cron pause <job_id>`), how to read the stored outputs, and how to tune thresholds.
- A short summary to Andy of what changed, any deviations from this spec, and open risks.

## 12. Out of scope

Browser-driven portal login (reserved for the separate Felicity/Shine monitoring work), changes to the Qwen daily report pipeline, any write or control actions on plants, and any increase in NBI request frequency.
