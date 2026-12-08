"""I/O adapters: solar metrics service, TeslaBleHttpProxy, Open-Meteo."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- solar ----
@dataclass(frozen=True)
class SolarReading:
    pv_kw: float
    load_kw: float
    soc: float
    pv_today_kwh: float
    inverter_loads: tuple = ()


class SolarMetrics:
    """Reads http://<pi>:8000/metrics (github.com/home9464/solar_power_metrics)."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 15.0):
        self.url, self.timeout = url, timeout
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    def read(self) -> SolarReading | None:
        try:
            r = requests.get(self.url, headers=self.headers, timeout=self.timeout)
            r.raise_for_status()
            d = r.json()
        except Exception as e:  # network, 503 "No online inverters", bad JSON
            log.warning("solar metrics unavailable: %s", e)
            return None
        details = d.get("details") or []
        if any(x.get("status") != "online" for x in details):
            # A missing inverter makes the totals undercount load: unsafe to act on.
            log.warning("an inverter is offline; ignoring this reading")
            return None
        try:
            return SolarReading(
                pv_kw=float(d["total_pv_kw"]),
                load_kw=float(d["total_load_kw"]),
                soc=float(d["avg_battery_capacity_percentage"]),
                pv_today_kwh=float(d.get("total_pv_today_kwh") or 0.0),
                inverter_loads=tuple(float(x.get("load_power_kw") or 0.0) for x in details),
            )
        except (KeyError, TypeError, ValueError) as e:
            log.warning("unexpected metrics payload: %s", e)
            return None


# ---------------------------------------------------------------- tesla ----
CHARGING = {"Charging", "Starting"}


@dataclass(frozen=True)
class CarState:
    charging_state: str          # Charging | Starting | Stopped | Complete | Disconnected | NoPower
    battery_level: int
    charge_limit_soc: int
    actual_current: int
    voltage: int
    request_amps: int
    request_max_amps: int
    fetched_at: datetime

    @property
    def plugged_in(self) -> bool:
        return self.charging_state not in ("Disconnected", "")

    @property
    def charging(self) -> bool:
        return self.charging_state in CHARGING

    @property
    def wants_charge(self) -> bool:
        return self.plugged_in and self.charging_state != "Complete" and self.battery_level < self.charge_limit_soc


def _find(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            hit = _find(v, key)
            if hit is not None:
                return hit
    return None


class TeslaProxy:
    """TeslaBleHttpProxy (Fleet-API-shaped endpoints over Bluetooth)."""

    def __init__(self, base_url: str, vin: str, dry_run: bool = True):
        self.base = f"{base_url.rstrip('/')}/api/1/vehicles/{vin}"
        self.dry_run = dry_run

    def charge_state(self, wakeup: bool = False) -> CarState | None:
        params = {"endpoints": "charge_state"}
        if wakeup:
            params["wakeup"] = "true"
        try:
            r = requests.get(f"{self.base}/vehicle_data", params=params, timeout=60)
            j = r.json()
        except Exception as e:
            log.info("car not reachable: %s", e)
            return None
        cs = _find(j, "charge_state")
        if not cs:
            log.info("no charge_state (car asleep or out of range): %s", _find(j, "reason"))
            return None
        return CarState(
            charging_state=cs.get("charging_state") or "",
            battery_level=int(cs.get("battery_level") or 0),
            charge_limit_soc=int(cs.get("charge_limit_soc") or 100),
            actual_current=int(cs.get("charger_actual_current") or 0),
            voltage=int(cs.get("charger_voltage") or 0),
            request_amps=int(cs.get("charge_current_request") or cs.get("charge_amps") or 0),
            request_max_amps=int(cs.get("charge_current_request_max") or 0),
            fetched_at=datetime.now(),
        )

    def _cmd(self, name: str, body: dict | None = None, ok_reasons: tuple = ()) -> bool:
        if self.dry_run:
            log.info("DRY-RUN would send %s %s", name, body or "")
            return True
        try:
            r = requests.post(f"{self.base}/command/{name}", params={"wait": "true"}, json=body or {}, timeout=90)
            j = r.json()
        except Exception as e:
            log.warning("command %s failed: %s", name, e)
            return False
        ok = bool(_find(j, "result"))
        reason = str(_find(j, "reason") or "").lower()
        if not ok and any(r in reason for r in ok_reasons):
            return True          # e.g. stopping a car that already isn't charging
        if not ok:
            log.warning("command %s refused: %s", name, _find(j, "reason"))
        return ok

    def set_amps(self, amps: int) -> bool:
        return self._cmd("set_charging_amps", {"charging_amps": int(amps)})

    def start(self) -> bool:
        return self._cmd("charge_start")

    def stop(self, wake: bool = False) -> bool:
        if wake and not self.dry_run:
            self.charge_state(wakeup=True)   # best effort: make sure the car is listening
        return self._cmd("charge_stop", ok_reasons=("not_charging", "not charging", "is_not_charging"))


# -------------------------------------------------------------- weather ----
@dataclass(frozen=True)
class HourForecast:
    end: datetime        # Open-Meteo radiation is the mean over the hour ending here
    pv_kw: float         # estimated array output = ghi/1000 * learned scale
    cloud_pct: float
    ghi: float = 0.0     # forecast sunlight on flat ground, W/m2


@dataclass(frozen=True)
class Forecast:
    hours: list[HourForecast]
    sunrises: list[datetime]
    sunsets: list[datetime]
    fetched_at: datetime

    def energy_kwh(self, start: datetime, end: datetime) -> float:
        total = 0.0
        for h in self.hours:
            lo, hi = max(start, h.end - timedelta(hours=1)), min(end, h.end)
            if hi > lo:
                total += h.pv_kw * (hi - lo).total_seconds() / 3600.0
        return total

    def sun_up(self, now: datetime) -> bool:
        return any(r <= now < s for r, s in zip(self.sunrises, self.sunsets))

    def next_sunrise(self, now: datetime) -> datetime | None:
        return next((r for r in self.sunrises if r > now), None)

    def sunset_today(self, now: datetime) -> datetime | None:
        return next((s for s in self.sunsets if s.date() == now.date()), None)

    def next_day_window(self, now: datetime) -> tuple[datetime, datetime] | None:
        """The next sunrise..sunset that hasn't started yet."""
        for r, s in zip(self.sunrises, self.sunsets):
            if r > now:
                return r, s
        return None

    def hour_at(self, now: datetime) -> HourForecast | None:
        return next((h for h in self.hours if h.end - timedelta(hours=1) <= now < h.end), None)

    def ghi_at(self, now: datetime) -> float | None:
        h = self.hour_at(now)
        return h.ghi if h else None

    def takeover(self, now: datetime, house_kw: float) -> datetime | None:
        """Start of the next period where PV covers the house (after any deficit)."""
        thr = house_kw + 0.5
        seen_deficit = False
        for h in self.hours:
            if h.end <= now:
                continue
            if h.pv_kw < thr:
                seen_deficit = True
            elif seen_deficit:
                return h.end - timedelta(minutes=30)
        return None


class OpenMeteo:
    """Hourly sunlight forecast. Array output = sunlight x a per-hour ratio learned from the
    inverters' own readings (see planner.learned_profile), so no panel details are needed."""
    URL = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, lat: float, lon: float, scale_kw: float, peak_kw: float = 12.0):
        self.params = {
            "latitude": lat, "longitude": lon,
            "hourly": "shortwave_radiation,cloud_cover",
            "daily": "sunrise,sunset", "timezone": "auto", "forecast_days": 3,
        }
        self.scale_kw = scale_kw   # fallback kW per 1000 W/m2 for hours not learned yet
        self.profile: dict[int, float] = {}   # clock hour (start) -> learned kW per 1000 W/m2
        self.peak_kw = peak_kw                 # the array never makes more than this

    def ratio(self, hour_end: datetime) -> float:
        """This hour's learned ratio; an hour never measured (e.g. the longer days of spring)
        borrows the nearest measured hour, which carries the same shading pattern."""
        h = (hour_end - timedelta(hours=1)).hour
        for d in range(0, 4):
            for x in (h - d, h + d):
                if x in self.profile:
                    return self.profile[x]
        return self.scale_kw

    def fetch(self) -> Forecast | None:
        try:
            r = requests.get(self.URL, params=self.params, timeout=20)
            r.raise_for_status()
            d = r.json()
        except Exception as e:
            log.warning("forecast unavailable: %s", e)
            return None
        h, day = d["hourly"], d["daily"]
        hours = []
        for t, g, c in zip(h["time"], h["shortwave_radiation"], h["cloud_cover"]):
            end = datetime.fromisoformat(t)
            pv = min(self.peak_kw, (g or 0.0) / 1000.0 * self.ratio(end))
            hours.append(HourForecast(end, pv, c or 0.0, g or 0.0))
        return Forecast(
            hours=hours,
            sunrises=[datetime.fromisoformat(x) for x in day["sunrise"]],
            sunsets=[datetime.fromisoformat(x) for x in day["sunset"]],
            fetched_at=datetime.now(),
        )
