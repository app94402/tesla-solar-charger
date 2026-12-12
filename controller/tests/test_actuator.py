import threading
import time
import unittest

from app.logic import Limits
from app.main import Actuator, ProbeGate

CTL = {"start_delay_s": 90, "stop_delay_s": 180, "min_cycle_s": 300, "wake_retry_s": 600}


class SlowTesla:
    dry_run = True

    def __init__(self):
        self.release = threading.Event()

    def charge_state(self, wakeup=False):
        self.release.wait(5)
        return None


class Poll(unittest.TestCase):
    def test_slow_car_does_not_block_the_loop(self):
        t = SlowTesla()
        a = Actuator("car", t, Limits(), CTL, ProbeGate(300))
        t0 = time.time()
        a.poll(30, 300)
        a.poll(30, 300)          # still running: must not start a second request or wait
        self.assertLess(time.time() - t0, 0.5)
        t.release.set()
        a._poller.join(2)
        self.assertFalse(a._poller.is_alive())


class CarPower(unittest.TestCase):
    def make(self):
        from datetime import datetime
        from app.clients import CarState
        a = Actuator("car", SlowTesla(), Limits(), CTL, ProbeGate(300))
        a.car = CarState("Charging", 50, 90, 20, 240, 20, 32, datetime.now())
        return a

    def test_uses_car_report_when_newer(self):
        a = self.make()
        self.assertAlmostEqual(a.car_kw(240), 4.8)

    def test_uses_last_command_when_newer_than_report(self):
        a = self.make()
        a.commanded, a.commanded_at = 25, time.time() + 1
        self.assertAlmostEqual(a.car_kw(240), 6.0)


class OutOfContact(unittest.TestCase):
    class Tesla:
        dry_run = False

        def __init__(self):
            self.stops = 0

        def charge_state(self, wakeup=False):
            return None

        def stop(self, wake=False):
            self.stops += 1
            return False

    def make(self, state):
        from datetime import datetime
        from app.clients import CarState
        t = self.Tesla()
        a = Actuator("car", t, Limits(), CTL, ProbeGate(300))
        a.last_known = CarState(state, 50, 90, 10, 240, 10, 32, datetime.now())
        return a, t

    def test_keeps_trying_to_stop_car_last_seen_charging(self):
        a, t = self.make("Charging")
        self.assertIn("sending stop", a.step(0, False, urgent_stop=True))
        a._stopper.join(2)
        self.assertEqual(t.stops, 1)
        self.assertIn("STOP FAILED", a.step(0, False, urgent_stop=True))   # reported next tick
        a.last_blind_stop -= 61
        self.assertIn("sending stop", a.step(0, False, urgent_stop=True))  # and retried
        a._stopper.join(2)
        self.assertEqual(t.stops, 2)

    def test_plugged_in_car_stopped_when_night_load_unexplained(self):
        a, t = self.make("Stopped")
        self.assertEqual(a.step(0, False, urgent_stop=True), "")           # nothing suggests charging
        self.assertIn("sending stop", a.step(0, False, urgent_stop=True, suspect_hidden=True))


class ExternalChange(unittest.TestCase):
    class Tesla:
        dry_run = False

        def __init__(self):
            self.sets = []

        def set_amps(self, amps):
            self.sets.append(amps)
            return True

    def make(self, report_offset_s):
        from datetime import datetime, timedelta
        from app.clients import CarState
        t = self.Tesla()
        a = Actuator("car", t, Limits(), CTL, ProbeGate(300))
        a.commanded, a.commanded_at = 10, time.time() - 30
        at = datetime.fromtimestamp(a.commanded_at) + timedelta(seconds=report_offset_s)
        a.car = CarState("Charging", 23, 100, 6, 237, 6, 32, at)   # someone set 6 A in the app
        return a, t

    def test_newer_car_report_wins_and_is_corrected(self):
        a, t = self.make(report_offset_s=20)
        a.step(10, can_probe=False, urgent_stop=False)
        self.assertEqual(t.sets, [10])

    def test_report_from_before_our_command_is_ignored(self):
        a, t = self.make(report_offset_s=-5)
        a.step(10, can_probe=False, urgent_stop=False)
        self.assertEqual(t.sets, [])

    def test_slow_read_started_before_command_is_stamped_with_its_start(self):
        from datetime import datetime
        from app.clients import CarState
        t = self.Tesla()
        a = Actuator("car", t, Limits(), CTL, ProbeGate(300))
        def slow_read():
            # the read began before our command; the car still reports the old 20 A
            a.commanded, a.commanded_at = 5, time.time() + 10
            return CarState("Charging", 44, 100, 20, 240, 20, 32, datetime.now())
        t.charge_state = slow_read
        a._fetch()
        a.step(5, can_probe=False, urgent_stop=False)
        self.assertEqual(t.sets, [])     # trusts its own 5 A command, no flip back to 20 A


if __name__ == "__main__":
    unittest.main()


class GridCharger(unittest.TestCase):
    """A car drawing more than the inverters put out is on the grid charger: hands off."""

    def make(self, state="Charging", amps=20, age_s=0.0):
        a = Actuator("car", SlowTesla(), Limits(), {**CTL, "grid_detect_s": 30, "grid_margin_kw": 0.3},
                     ProbeGate(300))
        self.feed(a, state, amps, age_s)
        return a

    def feed(self, a, state="Charging", amps=20, age_s=0.0):
        from datetime import datetime, timedelta
        from app.clients import CarState
        a.car = CarState(state, 50, 90, amps, 240, amps, 32, datetime.now() - timedelta(seconds=age_s))

    def confirm(self, a, load_kw):
        a.update_grid(load_kw, 240)
        a.grid_since -= 31
        return a.update_grid(load_kw, 240)

    def test_car_above_inverter_output_is_on_grid(self):
        a = self.make(amps=20)                      # 4.8 kW
        a.update_grid(0.5, 240)
        self.assertTrue(a.hands_off)                # suspected: already hands off
        self.assertFalse(a.on_grid)
        self.assertIn("grid charger", self.confirm(a, 0.5))
        self.assertTrue(a.on_grid)

    def test_car_within_inverter_output_is_solar(self):
        a = self.make(amps=20)
        a.update_grid(5.3, 240)                     # house 0.5 + car 4.8 from the inverters
        self.assertFalse(a.hands_off)

    def test_report_right_after_our_command_is_ignored(self):
        a = self.make(amps=22)
        a.last_cmd_at = time.time()                 # we just cut it to 5 A; the report predates that
        a.update_grid(1.6, 240)
        self.assertFalse(a.hands_off)

    def test_stale_report_is_ignored(self):
        a = self.make(amps=22, age_s=120)
        a.update_grid(0.4, 240)
        self.assertFalse(a.hands_off)

    def test_stays_on_grid_while_plugged_in_and_stopped_or_asleep(self):
        a = self.make(amps=20)
        self.confirm(a, 0.5)
        self.feed(a, "Stopped", 0)
        a.update_grid(0.4, 240)
        self.assertTrue(a.on_grid)
        a.car = None                                # asleep / out of contact
        a.update_grid(0.4, 240)
        self.assertTrue(a.on_grid)
        self.assertFalse(a.maybe_still_charging(True))   # never blind-stopped

    def test_unplugging_clears(self):
        a = self.make(amps=20)
        self.confirm(a, 0.5)
        self.feed(a, "Disconnected", 0)
        self.assertIn("unplugged", a.update_grid(0.4, 240))
        self.assertFalse(a.hands_off)

    def test_back_within_inverter_output_clears_after_hold(self):
        a = self.make(amps=20)
        self.confirm(a, 0.5)
        a.update_grid(5.3, 240)
        self.assertTrue(a.on_grid)                  # one reading isn't enough
        a.solar_since -= 31
        self.assertIn("back in control", a.update_grid(5.3, 240))
        self.assertFalse(a.hands_off)

    def test_brief_mismatch_does_not_stick(self):
        a = self.make(amps=20)
        a.update_grid(0.5, 240)                     # one odd reading
        a.update_grid(5.3, 240)
        self.assertFalse(a.hands_off)
