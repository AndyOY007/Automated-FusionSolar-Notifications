"""
Expected-yield benchmark: the single source of truth for "what should a healthy plant make".

Used by daily_summary.py (8pm report), report.py (operator reports) and health_digest.py
(intraday health checks), which previously each kept their own 4.5 PSH x 0.80 copy.

Expected whole-day energy = kWp x yield_per_kwp(month), in kWh. The yield is kWh per kWp per
day and varies by month because Ghana's irradiance does: the rainy season (roughly Jun-Sep) is
dull, the dry months are clearer, and harmattan haze (roughly Dec-Feb) trims the clearest ones.

How the numbers were set (2026-11-28): fleet-wide daily yields pulled from the NBI
(getKpiStationDay) for Sep-Nov 2026, divided by each plant's kWp. Healthy plants (not the
persistent underperformers) ran ~2.6 in September, ~3.5 in October and ~3.3 in November.
Months with no measured data (Dec-Aug) are estimates from that pattern and the usual Ghana
seasons: re-check them against real data as it accumulates (see rollup.py's daily_plant_stats).

Units: kWh per kWp per day. EFFICIENCY is only used to express a yield as peak sun hours
(psh = yield / EFFICIENCY) for the reports that still show a PSH figure.
"""

from __future__ import annotations

EFFICIENCY: float = 0.80

# month number -> expected kWh per kWp per day
MONTHLY_YIELD: dict = {
    1: 3.2,   # harmattan (estimate)
    2: 3.3,   # harmattan easing (estimate)
    3: 3.5,   # hot, clear (estimate)
    4: 3.5,   # (estimate)
    5: 3.3,   # rains starting (estimate)
    6: 2.6,   # rainy season (estimate)
    7: 2.6,   # rainy season (estimate)
    8: 2.6,   # rainy season / "little dry season" (estimate)
    9: 2.6,   # measured: healthy plants ~2.6, fleet median 2.46
    10: 3.5,  # measured: fleet median 3.36, healthy plants ~3.5
    11: 3.2,  # measured: fleet median 3.0, healthy plants ~3.3
    12: 3.2,  # harmattan (estimate)
}


def yield_per_kwp(month: int) -> float:
    """Expected kWh per kWp for a whole day in `month` (1-12)."""
    return MONTHLY_YIELD[month]


def psh(month: int) -> float:
    """The month's yield expressed as peak sun hours at EFFICIENCY, to one decimal."""
    return round(MONTHLY_YIELD[month] / EFFICIENCY, 1)
