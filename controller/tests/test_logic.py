import unittest
from dataclasses import replace

from app.logic import max_amps_allowed, CarSlot, Limits, Plan, Snapshot, allocate, decide, guard_plan, morning_floor_from_forecast

LIM = Limits()
BANK_FIRST = Plan(battery_target_kw=6.0, morning_floor_soc=50, night_max_amps=12)


def snap(**kw):
    base = dict(pv_kw=0.0, load_kw=0.5, soc=60, car_kw=0.0, voltage=240, car_max_amps=48,
                sun_up=True, hours_to_takeover=12, house_night_kw=0.5)
    base.update(kw)
    return Snapshot(**base)


class Day(unittest.TestCase):
    def test_surplus_beyond_battery_goes_to_car(self):
        # 11 kW PV, house 0.5, car already at 16 A (3.84 kW), bank taking 6 -> still 0.66 kW spare
        d = decide(snap(pv_kw=11.0, load_kw=0.5 + 3.84, car_kw=3.84), BANK_FIRST, LIM, probing_allowed=False)
        self.assertEqual(d.amps, 18)

    def test_curtailed_pv_is_probed_upward(self):
        # Bank full share (6 kW), PV exactly matches demand: inverters may be curtailing.
        d = decide(snap(pv_kw=0.5 + 3.84 + 6.0, load_kw=0.5 + 3.84, car_kw=3.84), BANK_FIRST, LIM)
        self.assertTrue(d.can_probe)
        self.assertEqual(d.amps, 17)

    def test_probe_from_zero_starts_at_min_amps(self):
        d = decide(snap(pv_kw=6.5, load_kw=0.5), BANK_FIRST, LIM)
        self.assertEqual(d.amps, LIM.min_amps)

    def test_no_probe_when_bank_short(self):
        d = decide(snap(pv_kw=4.0, load_kw=0.5), BANK_FIRST, LIM)
        self.assertEqual(d.amps, 0)

    def test_cloud_reduces_car(self):
        # car at 24 A (5.76 kW) but PV fell to 7 kW: bank would only get 0.74 kW
        d = decide(snap(pv_kw=7.0, load_kw=0.5 + 5.76, car_kw=5.76), BANK_FIRST, LIM, probing_allowed=False)
        self.assertEqual(d.amps, 0)  # 0.5 kW left for the car < 5 A minimum

    def test_lower_bank_share_gives_car_more(self):
        plan = replace(BANK_FIRST, battery_target_kw=2.0)
        d = decide(snap(pv_kw=8.5, load_kw=0.5), plan, LIM, probing_allowed=False)
        self.assertEqual(d.amps, 25)  # (8.5 - 0.5 - 2.0) kW / 240 V

    def test_bank_below_car_floor_refills_at_full_rate(self):
        plan = replace(BANK_FIRST, battery_target_kw=1.0)
        d = decide(snap(pv_kw=6.0, load_kw=0.5, soc=30), plan, LIM, probing_allowed=False)
        self.assertEqual(d.amps, 0)

    def test_taper_near_full_frees_pv_for_car(self):
        d = decide(snap(pv_kw=6.0, load_kw=0.5, soc=99), BANK_FIRST, LIM, probing_allowed=False)
        self.assertGreater(d.amps, 15)

    def test_inverter_capacity_caps_car(self):
        d = decide(snap(pv_kw=14.0, load_kw=2.0, soc=99), BANK_FIRST, LIM, probing_allowed=False)
        self.assertEqual(d.amps, 29)  # (9.0 - 2.0) kW / 240 V

    def test_daytime_battery_to_car_limited_by_budget(self):
        plan = Plan(battery_target_kw=-3.0, morning_floor_soc=50, night_max_amps=0)
        d = decide(snap(pv_kw=0.5, load_kw=0.5, soc=55, hours_to_takeover=16), plan, LIM, False)
        self.assertEqual(d.amps, 0)  # 5 % above floor over 16 h is far below 5 A


class Night(unittest.TestCase):
    FLOOR30 = replace(BANK_FIRST, morning_floor_soc=30, night_max_amps=10)

    def test_never_below_car_floor(self):
        d = decide(snap(sun_up=False, soc=35), self.FLOOR30, LIM)
        self.assertEqual(d.amps, 0)

    def test_full_bank_charges_car_at_night_cap(self):
        # 100% -> 30%: 26.25 - 1.5 - 0.5*18 = 15.75 kWh spare -> charge at the 10 A cap
        d = decide(snap(sun_up=False, soc=100, hours_to_takeover=18), self.FLOOR30, LIM)
        self.assertEqual(d.amps, 10)

    def test_no_car_if_bank_was_not_full_at_sunset(self):
        d = decide(snap(sun_up=False, soc=80, hours_to_takeover=12, bank_full_at_sunset=False), self.FLOOR30, LIM)
        self.assertEqual(d.amps, 0)

    def test_stops_when_spare_runs_out(self):
        # 45% at 22:00, 13 h to takeover: 5.6 - 1.5 - 6.5 < 0
        d = decide(snap(sun_up=False, soc=45, hours_to_takeover=13, car_kw=2.4), self.FLOOR30, LIM)
        self.assertEqual(d.amps, 0)

    def test_new_session_needs_an_hours_worth(self):
        # spare ~0.9 kWh: a running session continues, a new one doesn't start
        s = dict(sun_up=False, soc=50, hours_to_takeover=10)
        self.assertEqual(decide(snap(**s), self.FLOOR30, LIM).amps, 0)
        self.assertEqual(decide(snap(car_kw=2.4, **s), self.FLOOR30, LIM).amps, 10)

    def test_night_cap_zero_disables(self):
        d = decide(snap(sun_up=False, soc=95, hours_to_takeover=4), replace(BANK_FIRST, night_max_amps=0), LIM)
        self.assertEqual(d.amps, 0)


class Guards(unittest.TestCase):
    def test_plan_clamped(self):
        p = guard_plan(Plan(battery_target_kw=-20, morning_floor_soc=5, night_max_amps=99), LIM)
        self.assertEqual((p.battery_target_kw, p.morning_floor_soc, p.night_max_amps), (-3.0, 30.0, 32))

    def test_morning_floor_follows_forecast(self):
        house_day = 0.6 * 10
        self.assertEqual(morning_floor_from_forecast(60, house_day, LIM), 30)       # big clear day
        self.assertEqual(morning_floor_from_forecast(10, house_day, LIM), 60)       # dark day
        self.assertEqual(morning_floor_from_forecast(None, house_day, LIM), 50)     # no forecast
        mid = morning_floor_from_forecast(35, house_day, LIM)
        self.assertTrue(25 < mid < 60)


class TwoCars(unittest.TestCase):
    cars = [CarSlot("A", 32, priority=70), CarSlot("B", 32, priority=40)]

    def test_lowest_priority_value_gets_the_charger(self):
        self.assertEqual(allocate(20, self.cars, LIM), {"B": 20, "A": 0})

    def test_only_one_car_even_with_spare_current(self):
        self.assertEqual(allocate(40, self.cars, LIM), {"B": 32, "A": 0})

    def test_below_min_amps_is_zero(self):
        self.assertEqual(allocate(3, self.cars, LIM), {"B": 0, "A": 0})


class NearFullAndSplitPhase(unittest.TestCase):
    def snap(self, **kw):
        base = dict(pv_kw=3.8, load_kw=0.4, soc=90, car_kw=0.0, voltage=240, car_max_amps=32, sun_up=True,
                    hours_to_takeover=18, house_night_kw=0.45)
        base.update(kw)
        return Snapshot(**base)

    def test_learned_bank_limit_lets_car_take_throttled_pv(self):
        # 90%: model says bank takes ~4-5 kW, but it really takes 3.4 and the panels are throttled
        plan = Plan(6.0, 50, 5, "t", "")
        without = decide(self.snap(), plan, LIM_SP)
        learned = decide(self.snap(bank_accept_kw=3.4), plan, LIM_SP)
        self.assertEqual(without.amps, 0)
        self.assertGreaterEqual(learned.amps, LIM_SP.min_amps)   # probe starts the car

    def test_per_inverter_cap_when_house_on_one_leg(self):
        # 4 kW of house all on inverter 1: total cap would allow (9.5-4)/0.24 = 22 A,
        # but inverter 1 only has 4.75-4 = 0.75 kW left -> car 2*0.75 kW = 6 A
        s = self.snap(pv_kw=12, load_kw=4.0, soc=50, inverter_loads=(4.0, 0.0))
        self.assertEqual(max_amps_allowed(s, 4.0, LIM_SP), 6)

    def test_per_inverter_cap_counts_only_half_the_car_per_leg(self):
        s = self.snap(pv_kw=12, load_kw=2.9, car_kw=2.4, soc=50, inverter_loads=(1.7, 1.2))
        self.assertEqual(max_amps_allowed(s, 0.5, LIM_SP), 32)


LIM_SP = Limits(inverter_max_kw=9.5)


class Hold(unittest.TestCase):
    def test_small_mismatch_holds_current(self):
        s = Snapshot(pv_kw=5.0, load_kw=5.1, soc=95, car_kw=14 * 0.24, voltage=240, car_max_amps=32,
                     sun_up=True, hours_to_takeover=18, house_night_kw=0.45)
        self.assertEqual(decide(s, Plan(0.0, 50, 5, "t", ""), LIM_SP, probing_allowed=False).amps, 14)

    def test_real_deficit_steps_down(self):
        s = Snapshot(pv_kw=5.0, load_kw=5.6, soc=95, car_kw=14 * 0.24, voltage=240, car_max_amps=32,
                     sun_up=True, hours_to_takeover=18, house_night_kw=0.45)
        self.assertLess(decide(s, Plan(0.0, 50, 5, "t", ""), LIM_SP, probing_allowed=False).amps, 14)


class DayLoan(unittest.TestCase):
    def snap(self, soc, car_kw=0.0):
        from app.logic import Snapshot
        return Snapshot(0.9, 1.5 + car_kw, soc, car_kw, 240, 32, True, 1.0, 0.5)

    def test_loan_lets_car_charge_on_weak_morning_sun(self):
        from app.logic import Plan, decide
        d = decide(self.snap(53), Plan(-3.0, 30, 0, "sunset"), Limits(), probing_allowed=False)
        self.assertEqual(d.amps, 10)                # 0.9 pv - 1.5 house + 3.0 loan = 2.4 kW

    def test_loan_stops_at_borrow_floor(self):
        from app.logic import Plan, decide
        d = decide(self.snap(40, car_kw=2.4), Plan(-3.0, 30, 0, "sunset"), Limits(), probing_allowed=False)
        self.assertEqual(d.amps, 0)


if __name__ == "__main__":
    unittest.main()
