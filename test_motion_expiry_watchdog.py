import unittest
from dataclasses import replace
from bounded_game_motion import GameObservation
from motion_expiry_watchdog import MotionExpiryWatchdog
from EDAP_data import FlagsInMainShip, FlagsSupercruise, Flags2SupercruiseAssistActive, FlagsIsInDanger

class TestMotionExpiryWatchdog(unittest.TestCase):
    def setUp(self):
        self.t, self.calls = 0., []
        self.obs = GameObservation(0, True, "fake-game", (1, 21, "fake-station"),
                                   FlagsInMainShip | FlagsSupercruise, 0, 0)
        self.poll = lambda: replace(self.obs, observed_at=self.t)
        self.half = lambda: self.calls.append("half")
        self.zero = lambda: self.calls.append("zero")
        self.token = "fake-caller"

    def lease(self, duration=2, **kwargs):
        config = dict(token=self.token, expected_client=self.obs.client_id,
                      expected_target=self.obs.target, mode="sc", seconds=duration,
                      monotonic=lambda: self.t, poll=lambda: self.poll(),
                      throttle_half=lambda: self.half(), throttle_zero=lambda: self.zero())
        config.update(kwargs)
        return MotionExpiryWatchdog(**config)

    def start(self, **kwargs):
        w = self.lease(**kwargs)
        self.assertEqual(w.start(self.token, clear_proof=True).state, "moving")
        return w

    def test_disconnect_expires(self):
        w = self.start()
        self.t = .74
        self.assertEqual(w.tick().state, "moving")
        self.t = .75
        r = w.tick()
        self.assertEqual((r.state, r.reason), ("stopped", "heartbeat_expired"))
        self.assertTrue(r.requires_speed_verification)
        self.assertEqual(self.calls, ["half", "zero"])
        self.assertFalse(w.heartbeat(self.token))
        w.tick()
        self.assertEqual(self.calls, ["half", "zero"])

    def test_heartbeat_cannot_extend_hard_bound(self):
        w = self.start(duration=1)
        self.t = .5
        self.assertTrue(w.heartbeat(self.token))
        self.t = .99
        self.assertTrue(w.heartbeat(self.token))
        self.t = 1.
        self.assertEqual(w.tick().reason, "hard_deadline")
        self.assertEqual(self.calls, ["half", "zero"])

    def test_wrong_and_late_heartbeat(self):
        w = self.start()
        self.t = .7
        self.assertFalse(w.heartbeat("wrong"))
        self.t = .76
        self.assertFalse(w.heartbeat(self.token))
        self.assertEqual(w.tick().state, "stopped")
        self.assertEqual(w.start(self.token, clear_proof=True).state, "stopped")
        self.assertEqual(self.calls, ["half", "zero"])

    def test_denies_bad_initial_context(self):
        for changed in (
            dict(foreground=False), dict(gui_focus=1), dict(client_id="other"),
            dict(target=(99, 22, "wrong")), dict(observed_at=-2),
            dict(flags=0), dict(flags2=Flags2SupercruiseAssistActive),
        ):
            with self.subTest(changed=changed):
                self.poll = lambda: replace(self.obs, **changed)
                self.assertEqual(self.lease().start(self.token, clear_proof=True).state, "denied")
        self.assertEqual(self.calls, [])

    def test_wrong_context_never_zero(self):
        w = self.start()
        self.obs = replace(self.obs, target=(99, 21, "other"))
        self.t = .2
        self.assertEqual(w.tick().state, "stopping")
        self.t = .56
        self.assertEqual(w.tick().state, "attention")
        self.assertEqual(self.calls, ["half"])

    def test_transient_torn_context_only_cleanup(self):
        w = self.start()
        self.poll = lambda: None
        self.t = .2
        self.assertEqual(w.tick().state, "stopping")
        self.assertFalse(w.heartbeat(self.token))
        self.poll = lambda: replace(self.obs, observed_at=self.t)
        self.t = .3
        self.assertEqual(w.tick().state, "stopped")
        self.assertEqual(self.calls, ["half", "zero"])

    def test_native_handoff(self):
        w = self.start()
        self.obs = replace(self.obs, flags2=Flags2SupercruiseAssistActive)
        self.t = .75
        self.assertEqual(w.tick().state, "handoff")
        self.assertEqual(self.calls, ["half"])

    def test_danger_zero_only(self):
        w = self.start()
        self.obs = replace(self.obs, flags=self.obs.flags|FlagsIsInDanger)
        self.assertEqual(w.tick().state, "stopped")
        self.assertEqual(self.calls, ["half", "zero"])

    def test_uncertain_zero_not_retried(self):
        def zero():
            self.calls.append("zero uncertain")
            raise RuntimeError()
        self.zero = zero
        w = self.start()
        self.t = .75
        self.assertEqual(w.tick().reason, "zero_outcome_uncertain")
        self.assertTrue(w.tick().needs_manual_attention)
        self.assertEqual(self.calls, ["half", "zero uncertain"])

    def test_uncertain_half_still_guarded_zero(self):
        def half():
            self.calls.append("half uncertain")
            raise RuntimeError()
        self.half = half
        w = self.lease()
        self.assertEqual(w.start(self.token, clear_proof=True).state, "stopped")
        self.assertEqual(self.calls, ["half uncertain", "zero"])

    def test_clock_regression_fails_closed(self):
        w = self.start()
        self.t = -.1
        self.assertEqual(w.tick().reason, "clock_unreliable")
        self.assertEqual(self.calls, ["half"])

    def test_proof_and_token_required(self):
        self.assertEqual(self.lease().start("wrong", clear_proof=True).state, "denied")
        self.assertEqual(self.lease().start(self.token, clear_proof=False).state, "denied")
        self.assertEqual(self.calls, [])

    def test_bounded_mode(self):
        with self.assertRaises(ValueError):
            self.lease(duration=8)
        with self.assertRaises(ValueError):
            self.lease(duration=float("nan"))

    def test_observation_freshness_checked_after_poll(self):
        w = self.start()
        def delayed():
            self.t += .6
            return self.obs
        self.poll = delayed
        self.assertEqual(w.tick().state, "stopping")
        self.assertEqual(self.calls, ["half"])

if __name__ == "__main__":
    unittest.main()
