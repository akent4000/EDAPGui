"""Cadence and bounded-lease regression tests for the game-only HUD planner."""
import unittest
from math import sin
from alignment_lab_candidate import Marker
from smooth_alignment_candidate import SmoothAlignmentLab


class BehindCadence(unittest.TestCase):
    def run_scenario(self, dt, scenario):
        a = SmoothAlignmentLab(enter=1.0, exit=.65,
                               prior_rates={'pitch': 12., 'yaw': 6.})
        for i in range(round(10 / dt)):
            t = i * dt
            if scenario == "stationary":
                p, y = 36, 116
            elif scenario == "slow":
                p, y = 36-.5*t+1.5*sin(6*t), 116-1.6*t+1.2*sin(8*t)
            else:
                p, y = 36+.5*t, 116+1.6*t
            d = a.step(Marker(p, y, .9, True), age=.06, observed_at=t)
            self.assertTrue(all(0 < q.duration <= a.MAX_LEASE for q in d.pulses))
            if d.status == "abort":
                self.assertFalse(d.pulses)
                self.assertEqual(d.source, "no_progress")
                return t
        return None

    def test_slow_no_false_abort(self):
        for dt in (.03, .05, .1, .15, .25, .4):
            with self.subTest(dt=dt):
                self.assertIsNone(self.run_scenario(dt, "slow"))

    def test_frozen_and_reversed_bounded(self):
        for dt in (.03, .05, .1, .15, .25, .4):
            for scenario in ("stationary", "reverse"):
                with self.subTest(dt=dt, scenario=scenario):
                    t = self.run_scenario(dt, scenario)
                    self.assertGreaterEqual(t, 1.8-1e-9)
                    self.assertLessEqual(t, 2.4+1e-9)

    def test_invalid_context_does_not_extend(self):
        a = SmoothAlignmentLab()
        n = Marker(30, 120, .95, True)
        self.assertTrue(a.step(n, observed_at=0).pulses)
        d = a.step(n, age=.26, observed_at=.1)
        self.assertEqual(d.status, "hold")
        self.assertFalse(d.pulses)
        d = a.step(n, confirmed_context=False, observed_at=.2)
        self.assertEqual(d.status, "abort")
        self.assertFalse(d.pulses)

    def test_missing_frame_releases_and_unleased_gap_not_counted(self):
        a = SmoothAlignmentLab()
        n = Marker(35, 120, .95, True)
        a.step(n, observed_at=0)
        a.step(n, observed_at=.2)
        d = a.step(None, observed_at=.3)
        self.assertFalse(d.pulses)
        d = a.step(n, observed_at=1.7)
        self.assertNotEqual(d.status, "abort")
        self.assertLess(max(v[3] for v in a.progress.values()), .5)


if __name__ == "__main__":
    unittest.main()
