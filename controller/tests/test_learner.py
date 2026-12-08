import unittest
from datetime import datetime, timedelta

from app.clients import Forecast, HourForecast, OpenMeteo, SolarReading
from app.main import PvLearner, Shared

DAY = datetime(2026, 12, 7)


def shared_with_ghi(ghi: float) -> Shared:
    hours = [HourForecast(DAY + timedelta(hours=h + 1), 0.0, 0.0, ghi) for h in range(24)]
    sh = Shared()
    sh.forecast = Forecast(hours, [], [], DAY)
    return sh


def feed(sh, learner, hour, pv, soc=60.0, n=120):
    for k in range(n):
        learner.add(sh, DAY + timedelta(hours=hour, seconds=30 * k), SolarReading(pv, 1.0, soc, 0.0))


class Learner(unittest.TestCase):
    def test_records_hour_ratio_when_hour_ends(self):
        sh, lr = shared_with_ghi(500.0), PvLearner(30)
        feed(sh, lr, 12, 7.0)
        self.assertEqual(sh.pv_hourly, {})          # hour not finished yet
        feed(sh, lr, 13, 8.0, n=1)
        self.assertEqual(sh.pv_hourly, {"2026-12-07": {"12": 14.0}})

    def test_throttled_hour_only_raises_a_known_value(self):
        sh, lr = shared_with_ghi(500.0), PvLearner(30)
        sh.pv_hourly = {"2026-12-06": {"12": 10.0}}
        feed(sh, lr, 12, 3.0, soc=90.0)            # bank nearly full: panels may be throttled
        feed(sh, lr, 13, 3.0, n=1)
        self.assertNotIn("2026-12-07", sh.pv_hourly)          # 6.0 < 10.0: ignored
        sh2, lr2 = shared_with_ghi(500.0), PvLearner(30)
        sh2.pv_hourly = {"2026-12-06": {"12": 4.0}}
        feed(sh2, lr2, 12, 3.0, soc=90.0)
        feed(sh2, lr2, 13, 3.0, n=1)
        self.assertEqual(sh2.pv_hourly["2026-12-07"], {"12": 6.0})   # made at least this much

    def test_skips_partly_observed_hours(self):
        sh, lr = shared_with_ghi(500.0), PvLearner(30)
        feed(sh, lr, 12, 7.0, n=20)
        feed(sh, lr, 13, 7.0, n=1)
        self.assertEqual(sh.pv_hourly, {})


class ForecastUsesProfile(unittest.TestCase):
    def test_learned_hour_overrides_fallback(self):
        w = OpenMeteo(0.0, 0.0, scale_kw=11.0)
        w.profile = {9: 1.3}
        self.assertEqual(w.ratio(datetime(2026, 12, 8, 10)), 1.3)   # hour 09-10
        self.assertEqual(w.ratio(datetime(2026, 12, 8, 11)), 1.3)   # 10-11 borrows 09-10
        self.assertEqual(w.ratio(datetime(2026, 12, 8, 16)), 11.0)  # nothing within 3 h: generic


class Seasons(unittest.TestCase):
    def test_hour_keeps_its_last_measurements_even_if_not_seen_lately(self):
        from app.planner import learned_profile
        hourly = {f"2026-06-{d:02d}": {"15": 9.0} for d in range(1, 8)}
        hourly.update({f"2026-06-{d:02d}": {"10": 5.0} for d in range(8, 20)})   # 15:00 not measured since
        self.assertEqual(learned_profile(hourly)[15], 9.0)

    def test_unlearned_hour_borrows_nearest_and_forecast_is_capped(self):
        from app.clients import OpenMeteo
        from datetime import datetime
        w = OpenMeteo(0, 0, scale_kw=11.0, peak_kw=12.0)
        w.profile = {9: 1.3, 14: 25.0}
        self.assertEqual(w.ratio(datetime(2026, 6, 1, 7)), 1.3)     # 06:00 hour -> nearest is 09:00
        self.assertEqual(w.ratio(datetime(2026, 6, 1, 18)), 25.0)   # 17:00 hour -> nearest is 14:00
        self.assertEqual(w.ratio(datetime(2026, 6, 1, 2)), 11.0)    # nothing near: generic guess
        self.assertEqual(min(w.peak_kw, 900 / 1000 * 25.0), 12.0)


if __name__ == "__main__":
    unittest.main()
