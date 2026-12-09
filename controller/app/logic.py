"""Charging decisions as pure functions: no I/O, so every rule is unit-testable.

Off-grid model: the inverters feed the house *and* the Wall Connector, so
`load_kw` from the solar service already includes the car. Battery flow is
estimated as `pv - load` (positive = charging the bank).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Limits:
    battery_kwh: float = 37.5
    car_floor_soc: float = 35.0        # car never pulls the bank below this, live
    day_borrow_floor_soc: float = 40.0 # daytime bank->car loans (sunny days) stop at this bank level
    morning_floor_min: float = 30.0    # lowest projected SoC at solar takeover (clear day ahead)
    morning_floor_max: float = 60.0    # projected SoC at takeover when the day ahead looks poor
    battery_max_charge_kw: float = 6.0
    taper_start_soc: float = 90.0      # above this the bank accepts less power
    taper_end_kw: float = 0.5          # acceptance at 100 %
    min_amps: int = 5
    max_amps: int = 32                 # Wall Connector / circuit rating
    inverter_max_kw: float = 9.0       # continuous output ceiling for house + car
    default_voltage: float = 240.0
    deadband_kw: float = 0.25
    probe_step_amps: int = 1
    reserve_margin_kwh: float = 1.5    # slack for forecast and measurement error
    max_battery_to_car_kw: float = 3.0 # cap on daytime battery->car when a plan allows it
    sunset_target_soc: float = 80.0    # bank should reach this by sunset; sun beyond that goes to the car
    sunset_target_good_soc: float = 70.0  # ...or only this when tomorrow's forecast is good


@dataclass(frozen=True)
class Plan:
    battery_target_kw: float   # PV kept for the home battery while the sun is up (<0 allows battery->car)
    morning_floor_soc: float   # projected SoC at next solar takeover must stay >= this
    night_max_amps: int        # cap when charging from the battery after dark; 0 = never
    source: str = "baseline"
    rationale: str = ""


@dataclass(frozen=True)
class Snapshot:
    pv_kw: float
    load_kw: float             # inverter output incl. the car
    soc: float
    car_kw: float              # what the car draws now (0 if not charging)
    voltage: float
    car_max_amps: int          # car-side limit (charge_current_request_max); 0 = unknown
    sun_up: bool
    hours_to_takeover: float   # hours until PV is expected to exceed house load again
    house_night_kw: float      # typical house load after dark
    bank_accept_kw: float | None = None   # learned from the inverters near full; overrides the taper model
    inverter_loads: tuple = ()  # each inverter's output (kW), incl. its half of the car (split-phase)
    bank_full_at_sunset: bool = True   # overnight car charging is only allowed after the bank filled up


@dataclass(frozen=True)
class Decision:
    amps: int                  # 0 = car should not charge
    reason: str
    battery_flow_kw: float
    house_kw: float
    can_probe: bool = False    # battery is getting its share; PV may be curtailed


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def battery_acceptance_kw(soc: float, lim: Limits) -> float:
    """How much charge power the bank can take at this SoC (linear taper near full)."""
    if soc <= lim.taper_start_soc:
        return lim.battery_max_charge_kw
    frac = (min(soc, 100.0) - lim.taper_start_soc) / (100.0 - lim.taper_start_soc)
    return lim.battery_max_charge_kw + frac * (lim.taper_end_kw - lim.battery_max_charge_kw)


def guard_plan(plan: Plan, lim: Limits) -> Plan:
    """Hard limits no plan can exceed."""
    return replace(
        plan,
        battery_target_kw=clamp(plan.battery_target_kw, -lim.max_battery_to_car_kw, lim.battery_max_charge_kw),
        morning_floor_soc=clamp(plan.morning_floor_soc, lim.morning_floor_min, lim.morning_floor_max),
        night_max_amps=int(clamp(plan.night_max_amps, 0, lim.max_amps)),
    )


CLEAR_DAY_MAX_CLOUD = 25.0   # daylight average cloud cover, %
CLEAR_DAY_MIN_RATIO = 1.0    # PV must still cover the house and refilling most of the bank


def harvest_ratio(pv_next_day_kwh: float | None, house_day_kwh: float, lim: Limits) -> float | None:
    """Forecast PV for the next day relative to what it must cover (house + refilling most of the bank)."""
    if pv_next_day_kwh is None:
        return None
    need = house_day_kwh + 0.6 * lim.battery_kwh
    return pv_next_day_kwh / max(need, 1.0)


def is_clear_day(ratio: float | None, avg_cloud_pct: float | None) -> bool:
    """Clear sky AND enough sun to refill (a clear winter day still has to do the job)."""
    return (ratio is not None and avg_cloud_pct is not None
            and avg_cloud_pct <= CLEAR_DAY_MAX_CLOUD and ratio >= CLEAR_DAY_MIN_RATIO)


CLOUDY_OK_RATIO = 1.2   # a cloudy day must forecast 20% more than it needs to count on it


def night_amps_from_forecast(clear: bool, ratio: float | None, clear_cap: int, lim: Limits) -> int:
    """Overnight car current from what tomorrow's sun can do for the bank.

    Clear day ahead -> the full cap (the bank refills tomorrow). Cloudy but still enough sun to
    refill -> trickle at the minimum. Cloudy/rainy with too little sun, or no forecast -> no car
    at night: the bank's energy is kept for the devices that run 24/7.
    """
    if clear:
        return clear_cap
    if ratio is not None and ratio >= CLOUDY_OK_RATIO:
        return lim.min_amps
    return 0


def morning_floor_from_forecast(pv_next_day_kwh: float | None, house_day_kwh: float, lim: Limits,
                                clear: bool = False) -> float:
    """Clear day ahead -> allow the deepest overnight dip; otherwise scale with the expected harvest."""
    ratio = harvest_ratio(pv_next_day_kwh, house_day_kwh, lim)
    if ratio is None:
        return 50.0
    if clear or ratio >= 1.5:
        return lim.morning_floor_min
    if ratio <= 0.8:
        return lim.morning_floor_max
    t = (1.5 - ratio) / 0.7
    return lim.morning_floor_min + t * (lim.morning_floor_max - lim.morning_floor_min)


NIGHT_MIN_SESSION_H = 1.0


def night_spare_kwh(s: Snapshot, plan: Plan, lim: Limits) -> float:
    """Bank energy the car may use tonight: what's above the morning floor, minus the house's
    own use until solar takes over in the morning, minus a safety margin."""
    above = (s.soc - plan.morning_floor_soc) / 100.0 * lim.battery_kwh
    return above - lim.reserve_margin_kwh - s.house_night_kw * max(s.hours_to_takeover, 0.0)


def battery_to_car_budget_kw(s: Snapshot, plan: Plan, lim: Limits) -> float:
    """Highest steady car power drawn from the bank that keeps both floors.

    Projection: soc_kwh - (house + car) * h >= morning_floor_kwh + margin, so
    car <= (soc - floor) * capacity - margin) / h - house.
    The live floor (car_floor_soc) is enforced separately and instantly.
    """
    if s.soc <= lim.car_floor_soc:
        return 0.0
    h = max(s.hours_to_takeover, 0.5)
    spare_kwh = (s.soc - plan.morning_floor_soc) / 100.0 * lim.battery_kwh - lim.reserve_margin_kwh
    return max(0.0, spare_kwh / h - s.house_night_kw)


def max_amps_allowed(s: Snapshot, house_kw: float, lim: Limits) -> int:
    v = s.voltage or lim.default_voltage
    caps = [float(lim.max_amps), (lim.inverter_max_kw - house_kw) * 1000.0 / v]
    n = len(s.inverter_loads)
    if n > 1:
        # Split-phase: the 240 V car draws equally from every inverter, but house loads may all
        # sit on one of them. Each inverter gets an equal share of the total limit.
        per_max = lim.inverter_max_kw / n
        for load in s.inverter_loads:
            house_here = max(0.0, load - s.car_kw / n)
            caps.append(n * (per_max - house_here) * 1000.0 / v)
    if s.car_max_amps > 0:
        caps.append(float(s.car_max_amps))
    return max(0, math.floor(min(caps)))


def _to_amps(kw: float, s: Snapshot, house_kw: float, lim: Limits) -> int:
    v = s.voltage or lim.default_voltage
    amps = min(math.floor(kw * 1000.0 / v), max_amps_allowed(s, house_kw, lim))
    return amps if amps >= lim.min_amps else 0


HOLD_BELOW_KW = 0.15   # hold the car's current while the bank is within this of its share (draining side)


def decide(s: Snapshot, plan: Plan, lim: Limits, probing_allowed: bool = True) -> Decision:
    plan = guard_plan(plan, lim)
    house_kw = max(0.0, s.load_kw - s.car_kw)
    flow = s.pv_kw - s.load_kw
    v = s.voltage or lim.default_voltage
    budget_kw = battery_to_car_budget_kw(s, plan, lim)

    if not s.sun_up:
        floor = plan.morning_floor_soc
        if s.soc <= lim.car_floor_soc:
            return Decision(0, f"night: bank {s.soc:.0f}% <= car floor {lim.car_floor_soc:.0f}%", flow, house_kw)
        if plan.night_max_amps <= 0:
            return Decision(0, "night: overnight charging off", flow, house_kw)
        if not s.bank_full_at_sunset:
            return Decision(0, f"night: bank didn't reach {lim.sunset_target_soc:.0f}% by sunset, no car tonight",
                            flow, house_kw)
        spare = night_spare_kwh(s, plan, lim)
        # A new session needs at least an hour's worth at the minimum current; a running one
        # continues until the spare runs out (recomputed every tick as the bank drains).
        start_kwh = lim.min_amps * v / 1000.0 * NIGHT_MIN_SESSION_H
        head = (f"night: {spare:.1f} kWh spare above {floor:.0f}% at solar takeover in "
                f"{s.hours_to_takeover:.1f} h (house {s.house_night_kw:.2f} kW)")
        if spare <= 0 or (s.car_kw <= 0 and spare < start_kwh):
            return Decision(0, head + " -> no car", flow, house_kw)
        amps = _to_amps(plan.night_max_amps * v / 1000.0, s, house_kw, lim)
        return Decision(amps, head + f" -> {plan.night_max_amps} A cap", flow, house_kw)

    # Daytime: the bank gets its share first, the car takes the rest.
    accept = battery_acceptance_kw(s.soc, lim)
    if s.bank_accept_kw is not None:
        accept = min(accept, max(0.0, s.bank_accept_kw))
    target = min(plan.battery_target_kw, accept)
    if s.soc < lim.car_floor_soc:
        target = accept                      # below the car floor: refill the bank at full rate
    elif target < 0 and plan.source == "sunset":
        if s.soc <= lim.day_borrow_floor_soc:
            target = 0.0                     # sunny-day loan, but not below the borrow floor
    elif target < 0:
        target = max(target, -budget_kw)     # battery->car only within the overnight budget

    error = flow - target                    # >0: more PV than the bank's share
    want_kw = s.car_kw + error
    can_probe = error >= -lim.deadband_kw and s.pv_kw > 0.2 and target >= 0   # no curtailment while lending
    if can_probe and probing_allowed:
        # The bank is getting its share, so the inverters may be curtailing PV.
        # Step up and watch whether PV follows; if not, `error` goes negative next tick.
        step_kw = (lim.min_amps if s.car_kw <= 0 else lim.probe_step_amps) * v / 1000.0
        want_kw = max(want_kw, s.car_kw + step_kw)

    probing = can_probe and probing_allowed
    if s.car_kw > 0 and not probing and -HOLD_BELOW_KW <= error <= lim.deadband_kw:
        want_kw = s.car_kw                   # close enough: hold the current rather than chase noise
    amps = _to_amps(want_kw, s, house_kw, lim)
    why = (f"day: flow {flow:+.2f} kW vs bank share {target:.2f} kW (accepts {accept:.1f}), "
           f"error {error:+.2f} -> car {want_kw:.2f} kW{' probe' if can_probe and probing_allowed else ''}")
    return Decision(amps, why, flow, house_kw, can_probe)


@dataclass(frozen=True)
class CarSlot:
    vin: str
    cap_amps: int        # min(charger rating, car's own max)
    priority: float      # lower charges first (e.g. battery % for "lowest_soc")


def allocate(total_amps: int, cars: list[CarSlot], lim: Limits) -> dict[str, int]:
    """One Wall Connector: only the first car in priority order gets current."""
    out = {c.vin: 0 for c in cars}
    if cars:
        first = min(cars, key=lambda c: c.priority)
        a = min(total_amps, first.cap_amps)
        out[first.vin] = a if a >= lim.min_amps else 0
    return out
