import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from app.clients import Forecast, HourForecast
from app.logic import Limits
from app.planner import Inputs, baseline, learned_profile, make_plan, sunset_bank_share

LIM = Limits()
NOW = datetime(2026, 12, 6, 23, 0)


def forecast(peak_kw: float, cloud: float = 5.0) -> Forecast:
    """Tomorrow 07:00-17:00 with a triangle of PV peaking at noon."""
    day = NOW.date() + timedelta(days=1)
    hours = []
    for hr in range(0, 48):
        end = datetime.combine(NOW.date(), datetime.min.time()) + timedelta(hours=hr + 1)
        h = end.hour
        pv = max(0.0, peak_kw * (1 - abs(h - 12) / 5)) if 7 < h <= 17 else 0.0
        hours.append(HourForecast(end, pv, cloud))
    sr = [datetime.combine(d, datetime.min.time()) + timedelta(hours=7) for d in (NOW.date(), day)]
    ss = [x + timedelta(hours=10) for x in sr]
    return Forecast(hours, sr, ss, NOW)


def inputs(f) -> Inputs:
    return Inputs(NOW, soc=70, pv_kw=0, house_day_kw=0.6, house_night_kw=0.5, cars=[], forecast=f, night_max_amps=12)


class Baseline(unittest.TestCase):
    def test_clear_tomorrow_lowers_floor_and_allows_full_night_cap(self):
        p = baseline(inputs(forecast(10.0)), LIM)
        self.assertEqual((p.morning_floor_soc, p.night_max_amps), (30, 12))

    def test_rainy_tomorrow_no_car_overnight(self):
        p = baseline(inputs(forecast(1.5, cloud=95)), LIM)
        self.assertEqual((p.morning_floor_soc, p.night_max_amps), (60, 0))

    def test_clear_winter_day_counts_as_clear(self):
        # ~30 kWh, cloudless: covers house + refill (ratio >= 1.0) even though it's a short day
        p = baseline(inputs(forecast(6.0)), LIM)
        self.assertEqual((p.morning_floor_soc, p.night_max_amps), (30, 12))

    def test_cloudy_day_without_margin_no_car(self):
        p = baseline(inputs(forecast(6.0, cloud=60)), LIM)   # ~30 kWh vs ~28 needed: too tight
        self.assertEqual(p.night_max_amps, 0)

    def test_cloudy_but_bright_day_trickles_at_min(self):
        p = baseline(inputs(forecast(10.0, cloud=60)), LIM)  # ~50 kWh: plenty even if cloudy
        self.assertEqual(p.night_max_amps, LIM.min_amps)
        self.assertTrue(30 <= p.morning_floor_soc < 60)

    def test_clear_sky_but_too_little_sun_is_not_clear(self):
        p = baseline(inputs(forecast(3.0)), LIM)   # ~15 kWh: can't refill
        self.assertEqual(p.night_max_amps, 0)

    def test_no_forecast_is_conservative(self):
        p = baseline(inputs(None), LIM)
        self.assertEqual((p.morning_floor_soc, p.night_max_amps), (50, 0))


class Plan(unittest.TestCase):
    def test_make_plan_is_guarded(self):
        plan, ctx = make_plan(inputs(forecast(10.0)), LIM)
        self.assertEqual(plan.source, "rules")
        self.assertGreaterEqual(plan.morning_floor_soc, LIM.morning_floor_min)
        self.assertIn("next_day", ctx["forecast"])


class Profile(unittest.TestCase):
    def test_each_hour_learned_separately(self):
        p = learned_profile({"2026-12-07": {"9": 1.3, "14": 25.2}})
        self.assertEqual(p, {9: 1.3, 14: 25.2})

    def test_median_of_recent_days_per_hour(self):
        hourly = {f"2026-12-{d:02d}": {"12": v} for d, v in zip(range(1, 10), [5, 5, 12, 12, 11, 12, 13, 30, 12])}
        self.assertEqual(learned_profile(hourly), {12: 12})   # last 7: 12 12 11 12 13 30 12

    def test_unlearned_hours_absent(self):
        self.assertEqual(learned_profile({}), {})


def afternoon(kw_per_hour: float, start_hour: int = 13, sunset_hour: int = 17, cloud: float = 0.0,
              tomorrow_kw: float | None = None) -> tuple:
    """Today from start_hour to sunset at a flat kw_per_hour; optionally a tomorrow (07-17) too."""
    now = datetime(2026, 12, 7, start_hour)
    hours = [HourForecast(now + timedelta(hours=k + 1), kw_per_hour, cloud, 500.0)
             for k in range(sunset_hour - start_hour)]
    sr, ss = [now.replace(hour=7)], [now.replace(hour=sunset_hour)]
    if tomorrow_kw is not None:
        t = now.replace(hour=0) + timedelta(days=1)
        hours += [HourForecast(t + timedelta(hours=h), tomorrow_kw if 8 <= h <= 17 else 0.0, 0.0, 500.0)
                  for h in range(1, 24)]
        sr.append(t.replace(hour=7))
        ss.append(t.replace(hour=17))
    return now, Forecast(hours, sr, ss, now)


CAR_MAX = LIM.max_amps * LIM.default_voltage / 1000.0


class SunsetTarget(unittest.TestCase):
    def test_car_first_when_peak_overflow_refills_bank(self):
        now, f = afternoon(12.0, cloud=60)          # 4 h x (12 - 0.5 - car) overflow ~15 kWh
        share, why = sunset_bank_share(70, 12.0, 0.5, 0.5, now, f, LIM)   # needs 3.75 kWh
        self.assertEqual(share, 0.0)
        self.assertIn("car first", why)

    def test_bank_takes_part_of_car_share_when_overflow_is_short(self):
        now, f = afternoon(8.0, cloud=60)           # no overflow above a full-rate car
        share, why = sunset_bank_share(70, 8.0, 0.5, 0.5, now, f, LIM)
        want, spare = 3.75 * 1.25, 4 * 7.5
        self.assertAlmostEqual(share, want / spare * min(7.5, CAR_MAX), places=2)
        self.assertIn("bank also takes", why)

    def test_not_enough_sun_bank_first(self):
        now, f = afternoon(2.0)                     # 6 kWh spare, needs 11 kWh
        share, why = sunset_bank_share(60, 2.0, 0.5, 0.5, now, f, LIM)
        self.assertEqual(share, LIM.battery_max_charge_kw)
        self.assertIn("bank first", why)

    def test_good_tomorrow_keeps_80_by_default(self):
        now, f = afternoon(8.0, cloud=60, tomorrow_kw=8.0)
        share, why = sunset_bank_share(72, 8.0, 0.5, 0.5, now, f, LIM)
        self.assertGreater(share, 0.0)
        self.assertIn("sunset target 80% (tomorrow good)", why)

    def test_good_tomorrow_can_lower_sunset_target(self):
        lim = replace(LIM, sunset_target_good_soc=70)
        now, f = afternoon(8.0, cloud=60, tomorrow_kw=8.0)
        self.assertEqual(sunset_bank_share(72, 8.0, 0.5, 0.5, now, f, lim)[0], 0.0)
        now, f = afternoon(8.0, cloud=60, tomorrow_kw=1.0)      # poor tomorrow: still aim for 80%
        self.assertGreater(sunset_bank_share(72, 8.0, 0.5, 0.5, now, f, lim)[0], 0.0)

    def test_sunny_day_lends_only_from_peak_overflow(self):
        now, f = afternoon(12.0, start_hour=10)     # overflow ~7 x 3.8 = 26.6 kWh; 53% needs 13.9 x 1.25
        share, why = sunset_bank_share(53, 0.9, 1.5, 0.5, now, f, LIM)
        self.assertLess(share, 0)
        self.assertGreaterEqual(share, -LIM.max_battery_to_car_kw)
        self.assertIn("lends", why)

    def test_no_loan_when_car_would_use_all_the_sun(self):
        now, f = afternoon(6.0, start_hour=10)      # plenty of spare, but a full-rate car takes it all
        self.assertGreaterEqual(sunset_bank_share(53, 0.9, 1.5, 0.5, now, f, LIM)[0], 0)

    def test_no_loan_when_cloudy(self):
        now, f = afternoon(12.0, start_hour=10, cloud=70)
        self.assertGreaterEqual(sunset_bank_share(53, 0.9, 1.5, 0.5, now, f, LIM)[0], 0)

    def test_no_loan_at_borrow_floor(self):
        now, f = afternoon(12.0, start_hour=10)
        self.assertGreaterEqual(sunset_bank_share(LIM.day_borrow_floor_soc, 0.9, 1.5, 0.5, now, f, LIM)[0], 0)

    def test_at_target_car_first(self):
        now, f = afternoon(8.0)
        self.assertEqual(sunset_bank_share(81, 8.0, 0.5, 0.5, now, f, LIM)[0], 0.0)

    def test_after_sunset_or_no_forecast_defers_to_plan(self):
        now, f = afternoon(8.0)
        self.assertIsNone(sunset_bank_share(80, 0, 0.5, 0.5, now.replace(hour=18), f, LIM))
        self.assertIsNone(sunset_bank_share(80, 8, 0.5, 0.5, now, None, LIM))


if __name__ == "__main__":
    unittest.main()
