import unittest
from datetime import datetime

from app.main import Shared, bank_full_at_sunset, night_key


class SunsetMemory(unittest.TestCase):
    def test_night_key_spans_midnight(self):
        self.assertEqual(night_key(datetime(2026, 12, 7, 20)), "2026-12-07")
        self.assertEqual(night_key(datetime(2026, 12, 8, 3)), "2026-12-07")

    def test_uses_soc_recorded_at_sunset(self):
        sh = Shared()
        sh.sunset_soc = {"2026-12-07": 95.0}
        self.assertTrue(bank_full_at_sunset(sh, datetime(2026, 12, 8, 2), 60.0, 90.0, sun_up=False))
        sh.sunset_soc = {"2026-12-07": 80.0}
        self.assertFalse(bank_full_at_sunset(sh, datetime(2026, 12, 7, 22), 99.0, 90.0, sun_up=False))

    def test_falls_back_to_current_soc(self):
        self.assertTrue(bank_full_at_sunset(Shared(), datetime(2026, 12, 7, 22), 92.0, 90.0, sun_up=False))


class HandsOffWindow(unittest.TestCase):
    def test_wraps_past_midnight(self):
        from datetime import datetime
        from app.main import in_hands_off_window as w
        d = lambda h, m=0: datetime(2026, 12, 8, h, m)
        self.assertTrue(w(d(18), "18:00", "10:00"))
        self.assertTrue(w(d(0, 55), "18:00", "10:00"))
        self.assertTrue(w(d(9, 59), "18:00", "10:00"))
        self.assertFalse(w(d(10), "18:00", "10:00"))
        self.assertFalse(w(d(17, 59), "18:00", "10:00"))
        self.assertFalse(w(d(12), "10:00", "10:00"))


if __name__ == "__main__":
    unittest.main()
