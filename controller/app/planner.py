"""Hourly plan from the weather forecast, by fixed rules.

Produces three numbers the 30-second loop applies: the home bank's share of PV,
the morning floor, and the overnight current cap. `logic.guard_plan` clamps them.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from .clients import Forecast
from .logic import (Limits, Plan, battery_acceptance_kw, guard_plan, harvest_ratio, is_clear_day,
                    morning_floor_from_forecast, night_amps_from_forecast)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Inputs:
    now: datetime
    soc: float
    pv_kw: float
    house_day_kw: float
    house_night_kw: float
    cars: list[dict]          # [{"name", "battery_pct", "charge_limit_pct", "plugged_in"}], None = unknown/asleep
    forecast: Forecast | None
    night_max_amps: int


def summary(i: Inputs, lim: Limits) -> dict:
    """What the plan was based on, for /status."""
    ctx: dict = {
        "now": i.now.strftime("%Y-%m-%d %H:%M"),
        "home_battery": {"soc_pct": round(i.soc, 1), "capacity_kwh": lim.battery_kwh,
                         "max_charge_kw": lim.battery_max_charge_kw,
                         "accepts_now_kw": round(battery_acceptance_kw(i.soc, lim), 2)},
        "pv_now_kw": round(i.pv_kw, 2),
        "house_load_kw": {"day_avg": round(i.house_day_kw, 2), "night_avg": round(i.house_night_kw, 2)},
        "cars": i.cars,
    }
    f = i.forecast
    if not f:
        ctx["forecast"] = None
        return ctx
    sunset = f.sunset_today(i.now)
    nxt = f.next_day_window(i.now)
    take = f.takeover(i.now, i.house_day_kw)
    fc: dict = {"sun_up_now": f.sun_up(i.now)}
    if sunset and i.now < sunset:
        fc["pv_rest_of_today_kwh"] = round(f.energy_kwh(i.now, sunset), 1)
        fc["hours_to_sunset"] = round((sunset - i.now).total_seconds() / 3600, 1)
    if nxt:
        r, s = nxt
        day_hours = [h for h in f.hours if r < h.end <= s + timedelta(hours=1)]
        fc["next_day"] = {
            "date": r.strftime("%Y-%m-%d"), "sunrise": r.strftime("%H:%M"), "sunset": s.strftime("%H:%M"),
            "pv_kwh": round(f.energy_kwh(r, s + timedelta(hours=1)), 1),
            "avg_cloud_pct": round(sum(h.cloud_pct for h in day_hours) / max(len(day_hours), 1)),
        }
    if take:
        fc["next_solar_takeover"] = take.strftime("%Y-%m-%d %H:%M")
    fc["next_24h"] = [
        {"hour": h.end.strftime("%d %H:00"), "pv_kw": round(h.pv_kw, 1), "cloud_pct": round(h.cloud_pct)}
        for h in f.hours if i.now < h.end <= i.now + timedelta(hours=24)
    ]
    ctx["forecast"] = fc
    return ctx


def baseline(i: Inputs, lim: Limits) -> Plan:
    f = i.forecast
    if not f:
        return Plan(lim.battery_max_charge_kw, 50.0, 0, "rules",
                    "no forecast: bank first, no car overnight")

    nxt = f.next_day_window(i.now)
    pv_next = f.energy_kwh(nxt[0], nxt[1] + timedelta(hours=1)) if nxt else None
    day_hours = ((nxt[1] - nxt[0]).total_seconds() / 3600) if nxt else 10.0
    house_day_kwh = i.house_day_kw * day_hours
    ratio = harvest_ratio(pv_next, house_day_kwh, lim)
    cloud = None
    if nxt:
        lit = [h.cloud_pct for h in f.hours if nxt[0] < h.end <= nxt[1] + timedelta(hours=1)]
        cloud = sum(lit) / len(lit) if lit else None
    clear = is_clear_day(ratio, cloud)
    floor = morning_floor_from_forecast(pv_next, house_day_kwh, lim, clear)
    night_amps = night_amps_from_forecast(clear, ratio, i.night_max_amps, lim)

    target = lim.battery_max_charge_kw
    why = [f"next day PV ~{pv_next:.0f} kWh ({ratio:.2f}x need), cloud {cloud:.0f}% -> "
           f"{'clear' if clear else 'not clear'}: morning floor {floor:.0f}%, "
           f"{f'night {night_amps} A' if night_amps else 'no car overnight (too little sun tomorrow)'}"
           if pv_next is not None and cloud is not None
           else "next day unknown -> 50% floor, no car overnight"]
    sunset = f.sunset_today(i.now)
    if f.sun_up(i.now) and sunset:
        hours_left = (sunset - i.now).total_seconds() / 3600
        fill_kwh = max(0.0, (95.0 - i.soc) / 100.0 * lim.battery_kwh)
        pv_rest = f.energy_kwh(i.now, sunset)
        spare = pv_rest - i.house_day_kw * hours_left - fill_kwh
        productive = sum(1 for h in f.hours
                         if i.now < h.end <= sunset + timedelta(hours=1) and h.pv_kw > i.house_day_kw + 1.0)
        if spare > 3.0 and productive >= 1:
            # Enough sun left to fill the bank anyway: give the car more now, not just the overflow.
            target = min(lim.battery_max_charge_kw, max(1.0, 1.3 * fill_kwh / productive))
            why.append(f"{pv_rest:.0f} kWh left today, bank needs {fill_kwh:.0f} -> bank share {target:.1f} kW")
        else:
            why.append(f"{pv_rest:.0f} kWh left today, bank needs {fill_kwh:.0f} -> bank first")
    return Plan(target, floor, night_amps, "rules", "; ".join(why))


def learned_profile(hourly: dict[str, dict], days: int = 7) -> dict[int, float]:
    """Array output (kW) per 1000 W/m2 of forecast sunlight, for each clock hour.

    `hourly` is date -> {hour: ratio}, one ratio per hour actually measured (see main.PvLearner).
    Shading, tilt and orientation make the ratio change a lot through the day, so each hour
    gets its own value: the median of that hour's last `days` measurements, so the
    profile follows the seasons and an hour not measured lately keeps its latest values.
    """
    days_sorted = [v for _, v in sorted(hourly.items())]
    out: dict[int, float] = {}
    for h in range(24):
        vals = sorted([float(d[str(h)]) for d in days_sorted if str(h) in d][-days:])
        if vals:
            m = len(vals) // 2
            med = vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2
            out[h] = round(max(0.0, min(40.0, med)), 2)
    return out


def make_plan(i: Inputs, lim: Limits) -> tuple[Plan, dict]:
    return guard_plan(baseline(i, lim), lim), summary(i, lim)


SUNSET_SAFETY = 1.25   # plan for 25% less spare sun than forecast


def spare_sun_kwh(forecast: Forecast, now: datetime, until: datetime, house_kw: float) -> float:
    """Forecast PV above the house's own load between now and `until`."""
    total = 0.0
    for h in forecast.hours:
        lo, hi = max(now, h.end - timedelta(hours=1)), min(until, h.end)
        if hi > lo:
            total += max(0.0, h.pv_kw - house_kw) * (hi - lo).total_seconds() / 3600.0
    return total


BORROW_MAX_CLOUD = 30.0   # only lend bank energy to the car when the rest of today is this clear
BORROW_MIN_KWH = 1.0      # not worth lending less than this


def mean_daylight_cloud(forecast: Forecast, now: datetime, until: datetime) -> float:
    cl = [h.cloud_pct for h in forecast.hours if now < h.end <= until + timedelta(hours=1) and h.ghi > 50]
    return sum(cl) / len(cl) if cl else 100.0


def tomorrow_is_good(forecast: Forecast, now: datetime, house_kw: float, lim: Limits) -> bool:
    """Same test as the nightly plan: the next daylight window is clear and sunny enough to refill."""
    nxt = forecast.next_day_window(now)
    if not nxt:
        return False
    pv = forecast.energy_kwh(nxt[0], nxt[1] + timedelta(hours=1))
    day_h = (nxt[1] - nxt[0]).total_seconds() / 3600
    lit = [h.cloud_pct for h in forecast.hours if nxt[0] < h.end <= nxt[1] + timedelta(hours=1)]
    cloud = sum(lit) / len(lit) if lit else None
    return is_clear_day(harvest_ratio(pv, house_kw * day_h, lim), cloud)


def sunset_bank_share(soc: float, pv_kw: float, house_now_kw: float, house_typ_kw: float,
                      now: datetime, forecast: Forecast | None, lim: Limits) -> tuple[float, str] | None:
    """How much of the solar surplus the bank should take *right now*, recomputed every tick.

    Sun -> car directly is the efficient path (sun -> bank -> car loses ~20% in two
    conversions), so the car comes first, up to its own maximum, and the bank gets what the car
    can't take. Only if that overflow won't bring the bank to its sunset target (sunset_target_good_soc when
    tomorrow looks good, else sunset_target_soc) does the bank also take a fraction of what the car could use.
    Returns None when there's no forecast or the sun is down: the hourly plan applies then.
    """
    if forecast is None:
        return None
    sunset = forecast.sunset_today(now)
    if not sunset or now >= sunset:
        return None
    good = tomorrow_is_good(forecast, now, house_typ_kw, lim)
    target = lim.sunset_target_good_soc if good else lim.sunset_target_soc
    tag = f"sunset target {target:.0f}% (tomorrow {'good' if good else 'not good'})"
    need = max(0.0, (target - soc) / 100.0 * lim.battery_kwh)
    surplus_now = max(0.0, pv_kw - house_now_kw)
    if need <= 0:
        return 0.0, f"bank {soc:.0f}% >= {tag}: car first"
    car_max = lim.max_amps * lim.default_voltage / 1000.0
    want = need * SUNSET_SAFETY
    spare = spare_sun_kwh(forecast, now, sunset, house_typ_kw)                 # all surplus left today
    overflow = spare_sun_kwh(forecast, now, sunset, house_typ_kw + car_max)    # what a full-rate car can't take
    if spare <= want:
        return lim.battery_max_charge_kw, (f"{tag}: bank needs {need:.1f} kWh, only ~{spare:.1f} kWh "
                                           f"spare sun left: bank first")
    excess = overflow - want
    cloud = mean_daylight_cloud(forecast, now, sunset)
    if soc > lim.day_borrow_floor_soc and excess >= BORROW_MIN_KWH and cloud <= BORROW_MAX_CLOUD:
        # Even with the car at full rate, the peak will overflow into the bank by more than it
        # needs: lend that extra now (spread over half the time left). Recomputed every tick,
        # so as the bank drains `need` grows and the loan shrinks to zero by itself.
        hours = max(1.0, (sunset - now).total_seconds() / 3600.0 * 0.5)
        borrow = min(lim.max_battery_to_car_kw, excess / hours)
        return -borrow, (f"{tag}, sunny (cloud {cloud:.0f}%): peak overflow ~{overflow:.1f} kWh covers the "
                         f"bank's {need:.1f} kWh with {excess:.1f} to spare: bank lends {borrow:.1f} kW")
    if overflow >= want:
        return 0.0, (f"{tag}: car first; sun beyond the car's {car_max:.1f} kW (~{overflow:.1f} kWh) "
                     f"covers the bank's {need:.1f} kWh")
    frac = (want - overflow) / (spare - overflow)
    return frac * min(surplus_now, car_max), (
        f"{tag}: bank needs {need:.1f} kWh, overflow ~{overflow:.1f} of ~{spare:.1f} kWh spare: "
        f"bank also takes {frac:.0%} of the car's share")
