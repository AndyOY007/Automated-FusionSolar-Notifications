# Demand-adjusted 7-day average

Spec: `health_analysis.md`. Code: `demand_adjust.py` (pure calculations), `dashboard_data.py`
(applies them per plant), `rollup.py` / `storage.py` (capture consumption and export).
Thresholds: `demand_adjustment:` in `health_config.yaml`.

## What it does

The plants are zero-export. When the facility uses less than the array could make, the inverter
curtails and kWh/kWp falls with nothing wrong. Each day is scored for evidence that low yield
was demand-driven, and that score weights the 7-day average:

| Step | Rule |
|---|---|
| Balance | `pv + import - export` vs consumption; error > 10 % -> DATA ERROR, day excluded |
| Reference | mean consumption of the previous 30 valid days (same weekday/weekend kind when >= 3 such days, else all days; needs >= 7 days) |
| Adequacy | consumption / reference |
| Solar contribution | pv / consumption |
| Demand-limited | adequacy < 70 % **and** contribution >= 80 % **and** export ~ 0 **and** balance ok |
| Weight | demand-limited: 0 (A < 0.5), 2A-1 (0.5-1.0), 1 (>= 1.0); every other valid day 1.0 |
| Average | sum(yield x weight) / sum(weight) over the last 7 calendar days; sum(weight) < 4.0 -> INSUFFICIENT DATA |

Health keeps the existing thresholds: >= 85 % of the month's benchmark is on track, below it
WARNING (below 60 % severity `critical`). WATCH is the 5-point band above 85 %
(`watch_margin`, 0 disables it). DEMAND-LIMITED is a separate `diagnostic` field (>= 2 demand-limited
days in the window) and DATA ERROR a separate `data_status` field, so neither overrides the
performance verdict. NOT PRODUCING is the old "down" case (fewer than 3 valid days in the
window), kept so a dead plant is not reported as merely "insufficient".

The original 7/30-day averages and legacy `status` are still computed and shown. Compare the
two on stored history with `python dashboard_data.py [--db PATH]`, and see one plant's day-by-day
working (reference, adequacy, weight, which days count, the arithmetic of both averages) with
`python dashboard_data.py --diagnose "plant name" [--days N]`.

## Rollout

1. Deploy `client.py` + `storage.py`; the poller adds `day_use_energy_kwh` /
   `day_export_energy_kwh` to `snapshots` itself on its next start (no extra API calls: the
   fields are in the `getStationRealKpi` response already fetched every poll).
2. Deploy `rollup.py`; it adds `consumption_kwh`, `export_kwh`, `import_kwh` to
   `daily_plant_stats` on its next run.
3. **No consumption history exists before step 1.** Days without consumption keep weight 1.0
   (flag `NO CONSUMPTION DATA`), i.e. the original behaviour. Demand-limited detection starts
   once 7 valid days have accumulated and is fully reference-backed after 30.
4. Rebuild the static dashboard (see `dashboard.md`).

## Limitations that affect accuracy

- **Grid import is not metered by the API.** It is derived as `consumption - pv + export`, so the
  balance check can only fail when that derivation goes negative (PV minus export exceeds
  reported consumption). It cannot catch a wrong consumption counter. A real import meter reading
  can be written to `daily_plant_stats.import_kwh` and is then used instead.
- **Consumption counters are cut at the last poll** (18:30 weekdays, 16:00 weekends), the same
  boundary as the PV counter, so the day's load after the last poll is not counted. Overnight
  load before the first poll is counted.
- **Prolonged low demand shifts the reference.** Low days stay in the 30-day reference, so
  adequacy drifts back toward 1 and weights rise as a low period continues. A permanent change in
  the facility's load is absorbed within about a month; a short dip is not.
- **Curtailment is inferred, not observed.** The inverter's power-limit state is not stored, so
  "demand-limited" means low demand plus high solar share plus no export, not a confirmed limit.
- **A 4-day dip is enough to give INSUFFICIENT DATA** (3 full days + 4 days at weight ~0.2 is
  under 4.0). This is the spec's rule; `min_effective_weight` adjusts it.
- Days whose rollup quality is `poor`, or whose yield is under 10 % of the benchmark, are not
  valid observations (same rule as the original average).
