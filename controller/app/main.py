"""Control loop: read solar + cars every tick, decide amps, actuate with hysteresis.

    python -m app.main                # uses /app/config.yaml
    CONFIG=./config.yaml python -m app.main
"""
from __future__ import annotations

import csv
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from .clients import CarState, Forecast, OpenMeteo, SolarMetrics, SolarReading, TeslaProxy
from .logic import CarSlot, Decision, Limits, Plan, Snapshot, allocate, decide, guard_plan
from .planner import Inputs, learned_profile, make_plan, sunset_bank_share

log = logging.getLogger("controller")


@dataclass
class Shared:
    """State shared between the control loop, planner thread and status server."""
    lock: threading.Lock = field(default_factory=threading.Lock)
    mode: str = "auto"                     # auto | observe
    plan: Plan | None = None
    plan_ctx: dict | None = None
    plan_at: datetime | None = None
    forecast: Forecast | None = None
    reading: SolarReading | None = None
    cars: dict = field(default_factory=dict)        # name -> CarState | None (None = asleep/unknown)
    car_summary: list = field(default_factory=list) # for the planner
    decision: Decision | None = None
    allocation: dict = field(default_factory=dict)
    house_day_kw: float = 0.6
    house_night_kw: float = 0.6
    pv_hourly: dict = field(default_factory=dict)   # date -> {hour: measured PV kW per 1000 W/m2}
    bank_accept: dict = field(default_factory=dict) # bank SoC % -> kW it actually takes when PV is throttled
    sunset_soc: dict = field(default_factory=dict)  # night (date of its sunset) -> bank SoC at sunset
    last_action: str = ""
    replan: threading.Event = field(default_factory=threading.Event)


def load_config() -> dict:
    with open(os.environ.get("CONFIG", "/app/config.yaml")) as f:
        return yaml.safe_load(f)


# ------------------------------------------------------------ time helpers --
def _fallback_times(cfg: dict, now: datetime) -> tuple[datetime, datetime]:
    sr = datetime.strptime(cfg["fallback_sunrise"], "%H:%M").time()
    ss = datetime.strptime(cfg["fallback_sunset"], "%H:%M").time()
    return datetime.combine(now.date(), sr), datetime.combine(now.date(), ss)


def sun_and_takeover(sh: Shared, cfg: dict, now: datetime) -> tuple[bool, float]:
    f = sh.forecast
    if f and f.fetched_at > now - timedelta(hours=6):
        take = f.takeover(now, sh.house_day_kw)
        if take:
            return f.sun_up(now), (take - now).total_seconds() / 3600
    sr, ss = _fallback_times(cfg["site"], now)
    sun_up = sr <= now < ss
    nxt = sr if now < sr else sr + timedelta(days=1)
    take = nxt + timedelta(hours=2)
    return sun_up, (take - now).total_seconds() / 3600


class PvLearner:
    """Averages measured PV over each clock hour and stores it as a ratio to that hour's
    forecast sunlight. Hours that may be curtailed (bank nearly full) or were only partly
    observed are skipped, so throttled panels don't teach it a low number."""
    FULL_SOC = 88.0   # from about here the inverters may throttle the panels

    KEEP_DAYS = 60    # long enough that an hour not measured lately (bank full) still has a value

    def __init__(self, tick_s: float):
        self.min_samples = max(1, int(1800 / tick_s))   # at least half the hour observed
        self.key: tuple | None = None
        self.sum = 0.0
        self.n = 0
        self.full = 0     # samples taken while the bank was nearly full (output may be throttled)

    def add(self, sh: "Shared", now: datetime, rd: SolarReading) -> None:
        key = (now.strftime("%Y-%m-%d"), now.hour)
        if key != self.key:
            self._finish(sh)
            self.key, self.sum, self.n, self.full = key, 0.0, 0, 0
        self.sum += rd.pv_kw
        self.n += 1
        if rd.soc >= self.FULL_SOC:
            self.full += 1

    def _finish(self, sh: "Shared") -> None:
        if not self.key or self.n < self.min_samples or not sh.forecast:
            return
        day, hour = self.key
        start = datetime.strptime(day, "%Y-%m-%d") + timedelta(hours=hour)
        ghi = sh.forecast.ghi_at(start + timedelta(minutes=30))
        if not ghi or ghi < 20:
            return
        ratio = round(self.sum / self.n / (ghi / 1000.0), 2)
        if self.full > self.n // 4:
            # Possibly throttled: the panels made at least this much, so it can only raise the
            # hour's value (summer afternoons run with the bank full and would never be learned).
            known = learned_profile(sh.pv_hourly).get(hour)
            if known is not None and ratio <= known:
                return
        sh.pv_hourly.setdefault(day, {})[str(hour)] = ratio
        sh.pv_hourly = dict(sorted(sh.pv_hourly.items())[-self.KEEP_DAYS:])


THROTTLE_MIN_SOC = 85.0


def pv_potential_kw(sh: "Shared", weather: "OpenMeteo | None", now: datetime) -> float | None:
    """What the panels should make right now, from forecast sunlight x this hour's learned ratio.
    None if this hour isn't learned yet or the sky isn't clear enough to trust it."""
    if not (weather and sh.forecast):
        return None
    # Afternoons often run with the bank nearly full, so those hours are rarely learned:
    # borrow the nearest learned hour (up to 2 h away) rather than give up.
    ratio = next((weather.profile[h] for h in (now.hour, now.hour - 1, now.hour + 1, now.hour - 2, now.hour + 2)
                  if h in weather.profile), None)
    h = sh.forecast.hour_at(now)
    if ratio is None or not h or h.cloud_pct > 30:
        return None
    return h.ghi / 1000.0 * ratio


def learn_bank_accept(sh: "Shared", rd: SolarReading, potential: float | None, tick_s: float) -> bool:
    """Near full, the inverters throttle the panels to house + car + what the bank still takes.
    When PV is well below its potential, the bank's charge rate is therefore its real limit."""
    if potential is None or rd.soc < THROTTLE_MIN_SOC:
        return False
    if not (rd.pv_kw < 0.75 * potential and potential - rd.pv_kw > 1.0):
        return False
    key, flow = str(int(rd.soc)), max(0.0, rd.pv_kw - rd.load_kw)
    old = sh.bank_accept.get(key)
    sh.bank_accept[key] = round(flow if old is None else old + (tick_s / 900.0) * (flow - old), 2)
    return True


def bank_accept_for(sh: "Shared", soc: float) -> float | None:
    s = int(soc)
    for k in (s, s - 1, s + 1):
        if str(k) in sh.bank_accept:
            return sh.bank_accept[str(k)]
    return None


def night_key(now: datetime) -> str:
    """The date of the sunset that started the current night."""
    return (now if now.hour >= 12 else now - timedelta(days=1)).strftime("%Y-%m-%d")


def in_hands_off_window(now: datetime, start: str, end: str) -> bool:
    """True if now's clock time is in [start, end); the window may wrap past midnight."""
    def mins(t: str) -> int:
        h, m = str(t).split(":")
        return int(h) * 60 + int(m)
    a, b, x = mins(start), mins(end), now.hour * 60 + now.minute
    if a == b:
        return False
    return a <= x < b if a < b else (x >= a or x < b)


def bank_full_at_sunset(sh: "Shared", now: datetime, soc: float, target: float, sun_up: bool) -> bool:
    if sun_up:
        return True
    at_sunset = sh.sunset_soc.get(night_key(now))
    return (at_sunset if at_sunset is not None else soc) >= target   # not running at sunset: use now


def weather_profile(sh: "Shared") -> dict:
    return {f"{h:02d}": v for h, v in sorted(learned_profile(sh.pv_hourly).items())}


# ------------------------------------------------------------- planner -----
def planner_thread(sh: Shared, cfg: dict, lim: Limits, weather: OpenMeteo | None):
    interval = cfg["planner"]["interval_min"] * 60
    while True:
        try:
            if weather:
                with sh.lock:
                    weather.profile = learned_profile(sh.pv_hourly)
                f = weather.fetch()
                if f:
                    with sh.lock:
                        sh.forecast = f
            with sh.lock:
                rd, cars = sh.reading, list(sh.car_summary)
            if rd:
                inputs = Inputs(
                    now=datetime.now(), soc=rd.soc, pv_kw=rd.pv_kw,
                    house_day_kw=sh.house_day_kw, house_night_kw=sh.house_night_kw,
                    cars=cars,
                    forecast=sh.forecast, night_max_amps=cfg["planner"]["night_max_amps"],
                )
                plan, ctx = make_plan(inputs, lim)
                with sh.lock:
                    sh.plan, sh.plan_ctx, sh.plan_at = plan, ctx, datetime.now()
                log.info("PLAN bank share %.1f kW, morning floor %.0f%%, night cap %d A | %s",
                         plan.battery_target_kw, plan.morning_floor_soc,
                         plan.night_max_amps, plan.rationale)
        except Exception:
            log.exception("planner error")
        sh.replan.wait(interval if sh.plan else 30)
        sh.replan.clear()


# ------------------------------------------------------------- actuator ----
class ProbeGate:
    """Shared across cars: once PV fails to follow a step up, stop probing for a while."""
    def __init__(self, cooldown_s: float):
        self.cooldown_s, self.until = cooldown_s, 0.0

    def allowed(self) -> bool:
        return time.time() >= self.until

    def block(self):
        self.until = time.time() + self.cooldown_s


class Actuator:
    """One per car: turns a target amps into set/start/stop commands with hysteresis."""
    KEEP_S = 180   # the car sits at the edge of Bluetooth range: ride through a few missed polls

    def __init__(self, name: str, tesla: TeslaProxy, lim: Limits, c: dict, gate: ProbeGate):
        self.name, self.tesla, self.lim, self.c, self.gate = name, tesla, lim, c, gate
        self.car: CarState | None = None
        self.last_known: CarState | None = None   # survives the car falling asleep
        self.last_poll = 0.0
        self._poller: threading.Thread | None = None
        self.commanded: int | None = None
        self.commanded_at = 0.0
        self.want_since: float | None = None
        self.zero_since: float | None = None
        self.last_startstop = 0.0
        self.last_wake_try = 0.0
        self.last_was_probe = False
        self.virtual_charging = False   # dry-run bookkeeping
        self.last_blind_stop = 0.0
        self._stopper: threading.Thread | None = None
        self.blind_note = ""
        self.last_cmd_at = 0.0            # last set/start/stop sent to the car
        self.on_grid = False              # plugged into the grid charger: never touched
        self.grid_since: float | None = None   # car drawing more than the inverters put out, since
        self.solar_since: float | None = None  # ...and back within the inverters' output, since

    # -- state ---------------------------------------------------------------
    @property
    def charging(self) -> bool:
        return bool(self.car and self.car.charging) or (self.tesla.dry_run and self.virtual_charging)

    def poll(self, tick_s: float, idle_s: float):
        """Refresh the car's state in the background: a car that is out of range can take a
        minute or more to time out, and the control loop must keep its 30 s rhythm meanwhile."""
        if self._poller and self._poller.is_alive():
            return
        now = time.time()
        if now - self.last_poll >= (tick_s if self.charging else idle_s):
            self.last_poll = now
            self._poller = threading.Thread(target=self._fetch, name=f"poll-{self.name}", daemon=True)
            self._poller.start()

    def _fetch(self):
        # Stamp the reading with when the request started: a Bluetooth read can take many
        # seconds, and one that began before our last command must not count as newer than it.
        started = datetime.now()
        car = self.tesla.charge_state()
        if car is not None:
            car = replace(car, fetched_at=started)
        if car is None and self.car and (datetime.now() - self.car.fetched_at).total_seconds() < self.KEEP_S:
            return          # a missed Bluetooth reply: keep the recent state rather than flip to "asleep"
        self.car = car
        if car:
            self.last_known = car

    def candidate(self) -> bool:
        """Could take current now: awake and wanting charge, or asleep but last seen plugged in."""
        if self.car:
            return self.car.wants_charge
        return bool(self.last_known and self.last_known.wants_charge)

    def cap_amps(self) -> int:
        k = self.car or self.last_known
        cap = self.lim.max_amps
        if k and k.request_max_amps > 0:
            cap = min(cap, k.request_max_amps)
        return cap

    def car_kw(self, default_v: float) -> float:
        if not (self.car and self.car.charging):
            return 0.0
        v = float(self.car.voltage) if self.car.voltage > 50 else default_v
        amps = self.car.actual_current
        # At a 10 s rhythm the car's report can predate our last command; the newer one wins.
        if self.commanded is not None and self.commanded_at > self.car.fetched_at.timestamp():
            amps = self.commanded
        return amps * v / 1000.0

    # -- grid charger ----------------------------------------------------------
    GRID_SETTLE_S = 20   # a report must start this long after our last command to be compared

    def reported_kw(self, default_v: float) -> float:
        """What the car itself says it draws (our own commands don't count here)."""
        if not (self.car and self.car.charging):
            return 0.0
        v = float(self.car.voltage) if self.car.voltage > 50 else default_v
        return self.car.actual_current * v / 1000.0

    @property
    def hands_off(self) -> bool:
        """On the grid charger, or looking like it: leave the car's current alone."""
        return self.on_grid or self.grid_since is not None

    def update_grid(self, inverter_load_kw: float, default_v: float) -> str:
        """Tell the grid charger from the solar one: the inverters' output includes everything the
        car draws from them, so a car drawing clearly more than that output is on the grid.

        The verdict holds while the car stays plugged in (also when it stops or falls asleep) and
        is dropped when it's unplugged or draws within the inverters' output for `grid_detect_s`.
        """
        car = self.car
        if car is None:
            return ""                         # out of contact: keep what we knew
        if not car.plugged_in:
            was = self.on_grid
            self.on_grid, self.grid_since, self.solar_since = False, None, None
            return "unplugged from the grid charger" if was else ""
        if not car.charging:
            self.grid_since = self.solar_since = None
            return ""
        report_t = car.fetched_at.timestamp()
        if report_t < self.last_cmd_at + self.GRID_SETTLE_S or time.time() - report_t > 60:
            return ""                         # report too close to our last command, or too old
        now = time.time()
        hold = self.c.get("grid_detect_s", 30)
        car_kw = self.reported_kw(default_v)
        if car_kw - inverter_load_kw > self.c.get("grid_margin_kw", 0.3):
            self.solar_since = None
            self.grid_since = self.grid_since or now
            if not self.on_grid and now - self.grid_since >= hold:
                self.on_grid = True
                return (f"on the grid charger (car {car_kw:.1f} kW > inverters {inverter_load_kw:.1f} kW): "
                        f"hands off while plugged in")
            return ""
        self.grid_since = None
        if self.on_grid:
            self.solar_since = self.solar_since or now
            if now - self.solar_since >= hold:
                self.on_grid, self.solar_since = False, None
                return f"charging from the inverters again (car {car_kw:.1f} kW): back in control"
        return ""

    # -- actuation -----------------------------------------------------------
    def _set(self, amps: int) -> str:
        self.last_cmd_at = time.time()
        if self.tesla.set_amps(amps):
            self.commanded, self.commanded_at = amps, time.time()
            return f"set {amps} A"
        return f"set {amps} A FAILED"

    def maybe_still_charging(self, suspect_hidden: bool) -> bool:
        """Out of contact, but it may well be charging: last seen charging, or last seen plugged in
        while the inverters show load the house can't explain."""
        k = self.last_known
        if self.car is not None or k is None or self.tesla.dry_run or self.on_grid:
            return False
        if (datetime.now() - k.fetched_at).total_seconds() > 24 * 3600:
            return False
        return k.charging or (suspect_hidden and k.plugged_in)

    def _blind_stop(self):
        ok = self.tesla.stop(wake=True)
        if ok and self.last_known:
            self.last_known = replace(self.last_known, charging_state="Stopped")
        self.blind_note = "stopped (car had been out of contact)" if ok else \
            "STOP FAILED: car is out of Bluetooth range and may still be charging"

    def step(self, amps: int, can_probe: bool, urgent_stop: bool, suspect_hidden: bool = False,
             charger_taken: bool = False) -> str:
        now = time.time()
        c = self.c
        self.want_since = (self.want_since or now) if amps > 0 else None
        self.zero_since = (self.zero_since or now) if amps == 0 else None
        cycle_ok = now - self.last_startstop >= c["min_cycle_s"]
        charging = self.charging

        if self.blind_note:
            note, self.blind_note = self.blind_note, ""
            return note
        if charger_taken and self.car is None:
            self.last_known = None     # another car is on the only charger: this one is unplugged
            return ""
        if amps == 0 and self.maybe_still_charging(suspect_hidden):
            # Never let a car we can't see keep draining the bank: keep trying to stop it.
            held = self.zero_since and now - self.zero_since >= c["stop_delay_s"]
            busy = self._stopper and self._stopper.is_alive()
            if (urgent_stop or held) and not busy and now - self.last_blind_stop >= 60:
                self.last_blind_stop = now
                self._stopper = threading.Thread(target=self._blind_stop, name=f"stop-{self.name}", daemon=True)
                self._stopper.start()
                return "car out of contact but may be charging: sending stop"
            return ""

        if self.car is None and not charging:
            # Asleep. Wake only if it was last seen plugged in and we have had surplus for a while.
            if not (self.candidate() and self.want_since and now - self.want_since >= c["start_delay_s"]
                    and now - self.last_wake_try >= c["wake_retry_s"]):
                return ""
            self.last_wake_try = now
            self.car = self.tesla.charge_state(wakeup=True)
            if not self.car:
                return "wanted to charge, car unreachable"
            self.last_known = self.car
        if self.car and not self.car.wants_charge:
            self.virtual_charging = False
            return ""

        if charging:
            if amps == 0:
                held = self.zero_since and now - self.zero_since >= c["stop_delay_s"]
                if urgent_stop or (held and cycle_ok):
                    self.last_startstop = now
                    self.virtual_charging = False
                    self.commanded = None
                    self.gate.block()
                    self.last_cmd_at = now
                    return "stop" if self.tesla.stop() else "stop FAILED"
                if self.commanded != self.lim.min_amps:
                    return self._set(self.lim.min_amps) + " (holding before stop)"
                return ""
            # Trust our own recent command until the car reports after it; a newer report wins,
            # so a change made in the Tesla app is corrected on the next tick.
            reported_at = self.car.fetched_at.timestamp() if self.car else 0.0
            if self.commanded is not None and now - self.commanded_at < 90 and reported_at <= self.commanded_at + 5:
                current = self.commanded
            else:
                current = self.car.request_amps if self.car else self.commanded
            if current is None or amps != current:
                if current is not None and amps < current and self.last_was_probe:
                    self.gate.block()   # PV didn't follow the last step up
                self.last_was_probe = bool(current is not None and amps > current and can_probe)
                return self._set(amps)
            return ""

        if self.want_since and now - self.want_since >= c["start_delay_s"] and cycle_ok:
            self.last_startstop = now
            msg = self._set(amps)
            ok = self.tesla.start()
            self.virtual_charging = ok
            self.last_was_probe = can_probe
            return f"{msg}, start" + ("" if ok else " FAILED")
        return ""


# --------------------------------------------------------------- status ----
def status_server(sh: Shared, host: str, port: int, mode_file: Path):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code: int, obj):
            body = json.dumps(obj, default=str, indent=1).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") not in ("", "/status"):
                return self._json(404, {"error": "try /status"})
            with sh.lock:
                self._json(200, {
                    "mode": sh.mode, "reading": sh.reading and asdict(sh.reading),
                    "cars": {n: c and asdict(c) for n, c in sh.cars.items()}, "allocation": sh.allocation,
                    "decision": sh.decision and asdict(sh.decision),
                    "plan": sh.plan and asdict(sh.plan), "plan_at": sh.plan_at,
                    "house_kw": {"day": round(sh.house_day_kw, 3), "night": round(sh.house_night_kw, 3)},
                    "pv_profile": weather_profile(sh),
                    "bank_accept_kw": dict(sorted(sh.bank_accept.items())),
                    "last_action": sh.last_action, "plan_context": sh.plan_ctx,
                })

        def do_POST(self):
            if self.path.rstrip("/") == "/replan":
                sh.replan.set()
                return self._json(200, {"ok": True})
            m = self.path.rstrip("/").removeprefix("/mode/")
            if m not in ("auto", "observe"):
                return self._json(400, {"error": "POST /mode/auto, /mode/observe or /replan"})
            with sh.lock:
                sh.mode = m
            mode_file.write_text(m)
            self._json(200, {"mode": m})

    ThreadingHTTPServer((host, port), H).serve_forever()


# ---------------------------------------------------------------- main -----
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    lim = Limits(**cfg["limits"])
    ctl = cfg["control"]
    data = Path(cfg.get("data_dir", "/data"))
    data.mkdir(parents=True, exist_ok=True)

    sh = Shared(house_day_kw=cfg["site"]["typical_house_kw"], house_night_kw=cfg["site"]["typical_house_kw"])
    state_file, mode_file = data / "state.json", data / "mode"
    if state_file.exists():
        s = json.loads(state_file.read_text())
        sh.house_day_kw = s.get("house_day_kw", sh.house_day_kw)
        sh.house_night_kw = s.get("house_night_kw", sh.house_night_kw)
        sh.pv_hourly = s.get("pv_hourly", {})
        sh.bank_accept = s.get("bank_accept", {})
        sh.sunset_soc = s.get("sunset_soc", {})
    if mode_file.exists():
        sh.mode = mode_file.read_text().strip() or "auto"

    solar = SolarMetrics(cfg["solar"]["url"], cfg["solar"].get("token"))
    gate = ProbeGate(ctl["probe_cooldown_s"])
    pv_learner = PvLearner(ctl["tick_s"])
    prev_sun_up: bool | None = None
    tcfg = cfg["tesla"]
    vehicles = [v for v in tcfg["vehicles"] if v.get("vin") and not str(v["vin"]).startswith("CHANGE")]
    if not vehicles:
        log.warning("no VINs configured yet: reading solar data and planning only")
    acts = [Actuator(v["name"], TeslaProxy(tcfg["proxy_url"], v["vin"], dry_run=ctl["dry_run"]), lim, ctl, gate)
            for v in vehicles]
    order = {v["name"]: i for i, v in enumerate(vehicles)}
    total_max = tcfg.get("total_max_amps") or lim.max_amps

    site = cfg["site"]
    weather = None
    if site.get("latitude") is not None and site.get("longitude") is not None:
        weather = OpenMeteo(site["latitude"], site["longitude"], site["pv_scale_kw"], site.get("pv_peak_kw", 12.0))
    else:
        log.warning("site.latitude/longitude not set: running without a weather forecast")
    threading.Thread(target=planner_thread, args=(sh, cfg, lim, weather), daemon=True).start()
    st = cfg["status"]
    threading.Thread(target=status_server, args=(sh, st["host"], st["port"], mode_file), daemon=True).start()
    log.info("started: dry_run=%s mode=%s cars=%s", ctl["dry_run"], sh.mode, [a.name for a in acts])

    default_plan = guard_plan(Plan(lim.battery_max_charge_kw, 50.0, 0, "startup", "no plan yet"), lim)
    last_reading_ok = time.time()
    prev_sun_up = None

    while True:
        t0 = time.time()
        now = datetime.now()
        try:
            rd = solar.read()
            if rd:
                last_reading_ok = t0
            for a in acts:
                a.poll(ctl["tick_s"], ctl["idle_car_poll_s"])

            sun_up, h_take = sun_and_takeover(sh, cfg, now)
            if prev_sun_up is not None and sun_up != prev_sun_up:
                sh.replan.set()   # sunrise/sunset: refresh the plan
            prev_sun_up = sun_up

            with sh.lock:
                sh.reading = rd
                sh.cars = {a.name: a.car for a in acts}
                sh.car_summary = [{"name": a.name, "battery_pct": k.battery_level, "charge_limit_pct": k.charge_limit_soc,
                                   "plugged_in": k.plugged_in, "awake": a.car is not None}
                                  for a in acts if (k := a.car or a.last_known)]
                plan = sh.plan or default_plan
                mode = sh.mode

            if not rd:
                if t0 - last_reading_ok > ctl["metrics_stale_s"] and mode == "auto":
                    for a in acts:
                        if a.car and a.car.charging and not a.hands_off:
                            msg = f"{a.name}: " + ("stop" if a.tesla.stop() else "stop FAILED") + " (solar metrics stale)"
                            log.warning(msg)
                            sh.last_action = msg
            else:
                # A car on the grid charger is never touched, and its power isn't the inverters'.
                grid_notes = [f"{a.name}: {m}" for a in acts if (m := a.update_grid(rd.load_kw, lim.default_voltage))]
                for m in grid_notes:
                    log.info(m)
                solar_acts = [a for a in acts if not a.hands_off]
                cands = [a for a in solar_acts if a.candidate()]
                # One Wall Connector: if a car we can see is plugged in, the others can't be, whatever
                # their stale last-known state says.
                on_charger = [a for a in solar_acts if a.car and a.car.plugged_in]
                if on_charger:
                    cands = [a for a in cands if a in on_charger]
                car_kw = sum(a.car_kw(lim.default_voltage) for a in solar_acts)
                volts = [float(a.car.voltage) for a in solar_acts
                         if a.car and a.car.charging and a.car.voltage > 50]
                v = sum(volts) / len(volts) if volts else lim.default_voltage
                cap = min(total_max, max(a.cap_amps() for a in cands)) if cands else lim.max_amps
                potential = pv_potential_kw(sh, weather, now)
                learn_bank_accept(sh, rd, potential, ctl["tick_s"])
                if prev_sun_up and not sun_up:          # sunset just happened: remember how full the bank got
                    sh.sunset_soc = dict(sorted({**sh.sunset_soc, night_key(now): rd.soc}.items())[-7:])
                    log.info("sunset: bank at %.0f%%", rd.soc)
                prev_sun_up = sun_up
                snap = Snapshot(rd.pv_kw, rd.load_kw, rd.soc, car_kw, v, cap, sun_up, h_take, sh.house_night_kw,
                                bank_accept_for(sh, rd.soc), rd.inverter_loads,
                                bank_full_at_sunset(sh, now, rd.soc, lim.sunset_target_soc, sun_up))
                share_note = ""
                if sun_up:
                    share = sunset_bank_share(rd.soc, rd.pv_kw, max(0.0, rd.load_kw - car_kw), sh.house_day_kw,
                                              now, sh.forecast, lim)
                    if share:
                        plan = replace(plan, battery_target_kw=share[0], source="sunset")
                        share_note = f" [{share[1]}]"
                d = decide(snap, plan, lim, gate.allowed())
                d = replace(d, reason=d.reason + share_note)

                # Learn the house's own load (excluding the cars), separately for day and night.
                k = ctl["tick_s"] / (3 * 3600)
                if sun_up:
                    sh.house_day_kw += k * (d.house_kw - sh.house_day_kw)
                else:
                    sh.house_night_kw += k * (d.house_kw - sh.house_night_kw)

                # Learn the array's output per unit of sunlight, hour by hour (replaces panel details).
                pv_learner.add(sh, now, rd)

                prio = tcfg.get("priority", "lowest_soc")
                # A car that is already charging keeps the charger (priority -1000) so cars don't swap.
                slots = [CarSlot(a.name, a.cap_amps(),
                                 (-1000 if a.charging else 0)
                                 + ((a.car or a.last_known).battery_level if prio == "lowest_soc" else order[a.name]))
                         for a in cands]
                alloc = allocate(d.amps, slots, lim)
                urgent = (not sun_up and rd.soc <= lim.car_floor_soc) or d.battery_flow_kw < -ctl["urgent_deficit_kw"]
                # At night, load well above the house's usual draw with no car in contact may be a car
                # that is charging out of Bluetooth range.
                suspect_hidden = (not sun_up and not any(a.charging for a in solar_acts)
                                  and rd.load_kw - sh.house_night_kw > 1.0)
                # In the hands-off window (default 18:00-10:00) the car may be on the grid:
                # no adjusting or stopping at all.
                night_hands_off = in_hands_off_window(now, ctl.get("hands_off_from", "18:00"),
                                                      ctl.get("hands_off_until", "10:00"))
                suspect_hidden = suspect_hidden and not night_hands_off
                if suspect_hidden:
                    log.warning("night load %.2f kW is %.2f kW above the house's usual: a car may be charging "
                                "out of Bluetooth range", rd.load_kw, rd.load_kw - sh.house_night_kw)
                actions = list(grid_notes)
                # Don't act on the "no plan yet" placeholder after a restart (it would stop a car that
                # tonight's real plan allows), unless the bank is already at the car floor.
                if mode == "auto" and night_hands_off:
                    actions.append(f"hands off {ctl.get('hands_off_from', '18:00')}-{ctl.get('hands_off_until', '10:00')} (car may be on grid)")
                elif mode == "auto" and sh.plan is None and rd.soc > lim.car_floor_soc:
                    actions.append("waiting for the first plan")
                elif mode == "auto":
                    for a in solar_acts:
                        other_on_charger = any(b is not a for b in on_charger)
                        msg = a.step(alloc.get(a.name, 0), d.can_probe, urgent, suspect_hidden,
                                     charger_taken=other_on_charger)
                        if msg:
                            actions.append(f"{a.name}: {msg}")
                action = "; ".join(actions)
                with sh.lock:
                    sh.decision, sh.allocation = d, alloc
                    if action:
                        sh.last_action = f"{now:%H:%M:%S} {action}"
                cars_txt = " ".join(
                    f"[{a.name} {a.car.charging_state} {a.car.battery_level}%/{a.car.charge_limit_soc}% "
                    f"{a.car.actual_current}A{' grid' if a.hands_off else ''}]" if a.car
                    else f"[{a.name} asleep{' grid' if a.hands_off else ''}]" for a in acts) or "[no cars]"
                log.info("pv %.2f load %.2f soc %.0f%% | %s | -> %d A %s | %s%s",
                         rd.pv_kw, rd.load_kw, rd.soc, cars_txt, d.amps, alloc or "", d.reason,
                         f" | ACTION {action}" if action else "")
                _history(data, now, rd, acts, d, alloc, plan, action)
                state_file.write_text(json.dumps({"house_day_kw": sh.house_day_kw,
                                                  "house_night_kw": sh.house_night_kw,
                                                  "pv_hourly": sh.pv_hourly,
                                                  "bank_accept": sh.bank_accept,
                                                  "sunset_soc": sh.sunset_soc}))
        except Exception:
            log.exception("tick failed")
        time.sleep(max(1.0, ctl["tick_s"] - (time.time() - t0)))


def _history(data: Path, now: datetime, rd: SolarReading, acts: list, d: Decision, alloc: dict,
             plan: Plan, action: str):
    path = data / f"history-{now:%Y-%m-%d}.csv"
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "pv_kw", "load_kw", "soc", "flow_kw", "house_kw", "target_amps", "allocation",
                        "cars", "bank_share_kw", "morning_floor", "plan_src", "action"])
        cars = " ".join((f"{a.name}:{a.car.charging_state}/{a.car.battery_level}%/{a.car.actual_current}A"
                         if a.car else f"{a.name}:asleep") + ("/grid" if a.hands_off else "") for a in acts)
        w.writerow([f"{now:%H:%M:%S}", rd.pv_kw, rd.load_kw, rd.soc, round(d.battery_flow_kw, 3),
                    round(d.house_kw, 3), d.amps, json.dumps(alloc), cars, round(plan.battery_target_kw, 2),
                    round(plan.morning_floor_soc, 1), plan.source, action])


if __name__ == "__main__":
    main()
