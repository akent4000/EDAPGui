"""Replay against real event shapes and synthetic failures, no gameplay IO."""
import unittest
from dataclasses import replace
from docking_validation_lab import DockingGate, Station, State, Evidence

S = Station("Pegasi Sector ID-G a12-3", "Havilland's Inheritance", 4262249475)
E = Evidence(S.system, S.name, S.name, "Request docking", True, True, True, 2, True, True, 7.4)

def event(kind, **kwargs):
    return {"timestamp": "2026-12-27T15:43:34Z", "event": kind,
            "StationName": S.name, "MarketID": S.market_id, **kwargs}

class TestGate(unittest.TestCase):
    def setUp(self):
        self.g = DockingGate(S)
    def start(self):
        self.assertTrue(self.g.begin(E, 10, 0))
    def grant(self):
        self.start()
        self.g.event(11, event("DockingRequested"), 1)
        self.g.event(12, event("DockingGranted", LandingPad=32), 1)
        self.assertEqual(self.g.state, State.GRANTED)
    def test_real_same_timestamp_replay(self):
        self.grant()
        self.g.event(13, {"event":"Music", "MusicTrack":"DockingComputer"}, 2)
        self.g.event(14, event("Docked", StarSystem=S.system), 123)
        self.assertEqual(self.g.state, State.COMPLETE)
        self.assertEqual(self.g.landing_pad, 32)
    def test_preconditions(self):
        for bad in [replace(E, selected_contact="Witt Town"), replace(E, destination="Witt Town"),
                    replace(E, system="Anandini"), replace(E, distance_km=None),
                    replace(E, distance_km=float("nan")), replace(E, distance_km=7.6),
                    replace(E, contacts_verified=False), replace(E, foreground=False),
                    replace(E, action_enabled=False), replace(E, gui_focus=3),
                    replace(E, action="Cancel docking"), replace(E, normal_space=False),
                    replace(E, stationary=False)]:
            with self.subTest(bad=bad):
                g=DockingGate(S)
                self.assertFalse(g.begin(bad, 10, 0))
                self.assertEqual(g.state, State.FAILED)
    def test_stale_grant_and_no_double_input(self):
        self.start()
        self.g.event(9, event("DockingGranted", LandingPad=2), 1)
        self.assertEqual(self.g.state, State.REQUESTED)
        self.assertFalse(self.g.begin(E, 12, 1))
    def test_wrong_market_id(self):
        self.start()
        self.g.event(11, event("DockingRequested", MarketID=3226702336), 1)
        self.assertEqual(self.g.reason, "wrong_station")
    def test_wrong_station_name(self):
        self.start()
        self.g.event(11, event("DockingRequested", StationName="Hennepin Terminal"), 1)
        self.assertEqual(self.g.reason, "wrong_station")
    def test_wrong_system(self):
        self.grant()
        self.g.event(13, event("Docked", StarSystem="Anandini"), 2)
        self.assertEqual(self.g.reason, "wrong_system")
    def test_denial_without_request_event(self):
        self.start()
        self.g.event(11, event("DockingDenied", Reason="Distance"), 1)
        self.assertEqual(self.g.state, State.FAILED)
        self.assertFalse(self.g.begin(E, 12, 2))
    def test_grant_without_request(self):
        self.start()
        self.g.event(11, event("DockingGranted", LandingPad=32), 1)
        self.assertEqual(self.g.reason, "unverified_grant")
    def test_grant_timeout(self):
        self.start()
        self.g.tick(12)
        self.assertEqual(self.g.reason, "grant_timeout")
    def test_dock_timeout(self):
        self.grant()
        self.g.tick(241)
        self.assertEqual(self.g.reason, "dock_timeout")
    def test_focus_loss(self):
        self.grant()
        self.g.tick(2, foreground=False)
        self.assertEqual(self.g.reason, "foreground_lost")
    def test_duplicate_request(self):
        self.start()
        self.g.event(11, event("DockingRequested"), 1)
        self.g.event(12, event("DockingRequested"), 2)
        self.assertEqual(self.g.reason, "duplicate_request")
    def test_docked_without_grant(self):
        self.start()
        self.g.event(11, event("Docked", StarSystem=S.system), 1)
        self.assertEqual(self.g.reason, "unverified_docked")
    def test_cancelled(self):
        self.grant()
        self.g.event(13, event("DockingCancelled"), 2)
        self.assertEqual(self.g.reason, "DockingCancelled:")

if __name__ == "__main__":
    unittest.main()
