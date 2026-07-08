"""Pump simulation engine for dewatering management."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field


@dataclass
class SumpConfig:
    name: str
    catchment_ha: float
    top_mud_m: float
    bottom_mud_m: float
    final_elv_m: float
    poly_vol_coefs: list   # [A0..A6]  V = sum(coef[i] * h^i)
    poly_h_coefs: list     # [A0..A6]  h = sum(coef[i] * V^i)


@dataclass
class PumpConfig:
    pump_id: str
    sump_name: str
    plan_hours: float
    plan_debit_m3h: float
    is_transfer: bool = False
    transfer_to_sump: str = ""
    pump_type: str = "water"        # "water" or "slurry"
    slurry_water_pct: float = 40.0
    restart_threshold_m3: float = 1000.0
    active_start: datetime.date | None = None
    active_end:   datetime.date | None = None


@dataclass
class WeatherDay:
    date: datetime.date
    rain_hours: float
    intensity_mm: float


@dataclass
class DayResult:
    date: datetime.date
    elevation: float
    volume: float           # water volume end-of-day (m³)
    mud_volume: float       # mud volume end-of-day (m³)
    inflow_m3: float        # rain water inflow
    outflow_m3: float       # water pumped out
    mud_outflow_m3: float   # mud pumped out
    kandas: bool            # water_vol < KANDAS_THRESHOLD_M3 at end of day
    kandas_lumpur: bool = False
    adjusted_hours: float | None = None  # legacy field kept for compatibility
    pump_ewh: dict = field(default_factory=dict)  # {pump_id: effective_hours}


KANDAS_THRESHOLD_M3 = 1000.0


def poly_eval(coefs: list, x: float) -> float:
    result = 0.0
    for i, c in enumerate(coefs):
        result += c * (x ** i)
    return result

_poly_eval = poly_eval


def mononobe_inflow(catchment_ha: float, rainfall_mm: float, rain_hours: float) -> float:
    if rain_hours <= 0 or rainfall_mm <= 0:
        return 0.0
    intensity_mm_hr = (rainfall_mm / 24.0) * (24.0 / rain_hours) ** (2.0 / 3.0)
    return (catchment_ha / 100.0) * intensity_mm_hr * 0.9 * 0.278 * (rain_hours * 3600.0)


def _pump_active(pump: PumpConfig, day: datetime.date, sim_start: datetime.date) -> bool:
    start = pump.active_start if pump.active_start is not None else sim_start
    if day < start:
        return False
    if pump.active_end is not None and day > pump.active_end:
        return False
    return True


def run_simulation(
    sumps: list[SumpConfig],
    pumps: list[PumpConfig],
    weather_scenarios: dict[str, list[WeatherDay]],
    initial_elevations: dict[str, float],
    sim_start_date: datetime.date | None = None,
    maintenance_schedule: dict[str, dict] | None = None,
) -> dict[str, dict[str, list[DayResult]]]:
    """
    Run daily water-balance simulation for every scenario.
    Returns {scenario_name: {sump_name: [DayResult, ...]}}
    """
    results: dict = {}

    for scenario_name, weather_days in weather_scenarios.items():
        if not weather_days:
            results[scenario_name] = {}
            continue

        effective_sim_start = sim_start_date or weather_days[0].date
        scenario_result: dict = {}

        for sump in sumps:
            sump_pumps        = [p for p in pumps if p.sump_name == sump.name]
            transfer_in_pumps = [p for p in pumps
                                 if p.is_transfer and p.transfer_to_sump == sump.name]

            # Initial volumes
            v_base    = max(0.0, _poly_eval(sump.poly_vol_coefs, sump.bottom_mud_m))
            init_elv  = initial_elevations.get(sump.name, sump.top_mud_m)
            v_init    = max(0.0, _poly_eval(sump.poly_vol_coefs, init_elv))
            v_top_mud = max(0.0, _poly_eval(sump.poly_vol_coefs, sump.top_mud_m))
            water_vol = max(0.0, v_init - v_top_mud)
            mud_vol   = max(0.0, v_top_mud - v_base)

            day_results: list[DayResult] = []

            def _eff_hours(p: PumpConfig, date: datetime.date) -> float:
                sched = maintenance_schedule or {}
                if p.pump_id in sched:
                    pump_sched = sched[p.pump_id]
                    if pump_sched:
                        d_min, d_max = min(pump_sched), max(pump_sched)
                        maint_h = pump_sched.get(date, 0.0) if d_min <= date <= d_max else 0.0
                        return max(0.0, 22.0 - maint_h)
                    return 22.0
                return p.plan_hours

            # Track which slurry pumps are stopped (waiting for mud to accumulate)
            slurry_stopped: dict[str, bool] = {
                p.pump_id: False
                for p in sump_pumps
                if p.pump_type == "slurry" and not p.is_transfer
            }

            for wd in weather_days:
                inflow     = mononobe_inflow(sump.catchment_ha, wd.intensity_mm, wd.rain_hours)
                mud_inflow = inflow * 0.05

                active_out    = [p for p in sump_pumps
                                 if not p.is_transfer
                                 and _pump_active(p, wd.date, effective_sim_start)]
                active_tr_out = [p for p in sump_pumps
                                 if p.is_transfer
                                 and _pump_active(p, wd.date, effective_sim_start)]
                active_tr_in  = [p for p in transfer_in_pumps
                                 if _pump_active(p, wd.date, effective_sim_start)]

                transfer_in_today = sum(
                    _eff_hours(p, wd.date) * p.plan_debit_m3h for p in active_tr_in)

                # ── Compute per-pump EWH based on available volume ───────
                water_out_today = 0.0
                mud_out_today   = 0.0
                day_pump_ewh: dict[str, float] = {}

                for p in active_out:
                    base_h = _eff_hours(p, wd.date)

                    if p.pump_type == "water":
                        if water_vol <= 0.0:
                            h = 0.0
                        else:
                            h = min(base_h, water_vol / p.plan_debit_m3h)
                        water_out_today += h * p.plan_debit_m3h

                    else:  # slurry
                        mud_pct  = 1.0 - p.slurry_water_pct / 100.0
                        mud_debit = p.plan_debit_m3h * mud_pct

                        # Check restart: if stopped, resume only when mud exceeds threshold
                        if slurry_stopped.get(p.pump_id, False):
                            if mud_vol >= p.restart_threshold_m3:
                                slurry_stopped[p.pump_id] = False

                        if slurry_stopped.get(p.pump_id, False) or mud_debit <= 0 or mud_vol <= 0.0:
                            h = 0.0
                        else:
                            h = min(base_h, mud_vol / mud_debit)
                            if h < base_h:
                                # Partial day — slurry will run dry after this
                                slurry_stopped[p.pump_id] = True

                        water_out_today += h * p.plan_debit_m3h * (p.slurry_water_pct / 100.0)
                        mud_out_today   += h * mud_debit

                    day_pump_ewh[p.pump_id] = round(h, 4)

                for p in active_tr_out:
                    h = _eff_hours(p, wd.date)
                    water_out_today += h * p.plan_debit_m3h
                    day_pump_ewh[p.pump_id] = round(h, 4)

                # ── Update volumes ───────────────────────────────────────
                water_vol = max(0.0, water_vol + inflow + transfer_in_today - water_out_today)
                mud_vol   = max(0.0, mud_vol + mud_inflow - mud_out_today)

                h_new = _poly_eval(sump.poly_h_coefs, water_vol + mud_vol)
                day_results.append(DayResult(
                    date=wd.date,
                    elevation=h_new,
                    volume=water_vol,
                    mud_volume=mud_vol,
                    inflow_m3=inflow,
                    outflow_m3=water_out_today,
                    mud_outflow_m3=mud_out_today,
                    kandas=(water_vol < KANDAS_THRESHOLD_M3),
                    kandas_lumpur=(mud_vol < KANDAS_THRESHOLD_M3),
                    pump_ewh=day_pump_ewh,
                ))

            scenario_result[sump.name] = day_results

        results[scenario_name] = scenario_result

    return results
