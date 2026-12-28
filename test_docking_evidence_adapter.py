import unittest
from dataclasses import replace
from docking_evidence_adapter import (DockingAdapter, PanelObservation, Cursor, LocaleEvidence,
                                      Station, State, MAIN_SHIP, distance_km)

S = Station("Pegasi Sector ID-G a12-3", "Havilland's Inheritance", 4262249475)
SYS=123456
ST = {"Flags": MAIN_SHIP, "GuiFocus": 2, "Destination_System": SYS, "Destination_Name": S.name}
SHIP={"status":"in_space","cur_star_system":S.system}
LOCALE=LocaleEvidence("en", "Request Docking", True)
OBS=PanelObservation(["CONTACTS"], ["HAVILLAND'S", "INHERITANCE"], ["Request", "Docking"],
                     ["7.4", "km"], S.name, 9.5, 9.5, 9.9, True, True, True, 123, 123, 0.1, 9.9)
TAIL=Cursor("Journal.2026",10)

def event(kind, **kwargs):
    return {"event":kind,"StationName":S.name,"MarketID":S.market_id,**kwargs}

class TestAdapter(unittest.TestCase):
    def make(self, locale=LOCALE): return DockingAdapter(S,SYS,locale)
    def start(self,a): self.assertTrue(a.begin(ST,SHIP,OBS,TAIL,10))
    def test_distance(self):
        for tokens, expected in [(["7,4", "\u043a\u043c"],7.4),(["7400 m"],7.4),(["7.4 km"],7.4),(["7.4"],None),(["7.4 km", "2 km"],None),(["7.O km"],None),(["7.4", "ls"],None)]:
            self.assertEqual(distance_km(tokens),expected)
    def test_happy_path(self):
        a=self.make(); self.start(a)
        a.accept_event(Cursor(TAIL.generation,11),event("DockingRequested"),11,True)
        a.accept_event(Cursor(TAIL.generation,12),event("DockingGranted",LandingPad=32),11,True)
        a.accept_event(Cursor(TAIL.generation,13),{"event":"Music"},12,True)
        a.accept_event(Cursor(TAIL.generation,14),event("Docked",StarSystem=S.system),120,True)
        self.assertEqual(a.gate.state,State.COMPLETE)
    def test_exact_name(self):
        for tokens in [["Havilland's"],["Havilland's Inheritance", "Witt Town"],["Havillands Inheritance"]]:
            a=self.make(); self.assertFalse(a.begin(ST,SHIP,replace(OBS,contact_tokens=tokens),TAIL,10))
        a=self.make(); self.assertTrue(a.begin(ST,SHIP,replace(OBS,contact_tokens=["Havilland\u2019s Inheritance"]),TAIL,10))
    def test_ru_unverified_fails_then_fixture_only(self):
        ru="\u0417\u0430\u043f\u0440\u043e\u0441\u0438\u0442\u044c \u0441\u0442\u044b\u043a\u043e\u0432\u043a\u0443"
        obs=replace(OBS,tab_tokens=["\u041a\u043e\u043d\u0442\u0430\u043a\u0442\u044b"],action_tokens=[ru],distance_tokens=["7,4 \u043a\u043c"])
        a=self.make(LocaleEvidence("ru",ru)); self.assertFalse(a.begin(ST,SHIP,obs,TAIL,10)); self.assertEqual(a.gate.reason,"unverified_locale_action")
        # Verification simulated by fixture only, not a real Russian screenshot.
        a=self.make(LocaleEvidence("ru",ru,True)); self.assertTrue(a.begin(ST,SHIP,obs,TAIL,10))
    def test_stale(self):
        a=self.make(); self.assertFalse(a.begin(ST,SHIP,replace(OBS,panel_observed_at=8),TAIL,10)); self.assertEqual(a.gate.reason,"stale_evidence")
    def test_wrong_action(self):
        a=self.make(); self.assertFalse(a.begin(ST,SHIP,replace(OBS,action_tokens=["Cancel docking"]),TAIL,10)); self.assertEqual(a.gate.reason,"action_label_mismatch")
    def test_no_stationary_or_wrong_distance(self):
        for o in [replace(OBS,distance_target="Witt Town"),replace(OBS,speed_mps=None),replace(OBS,speed_mps=7),replace(OBS,action_selected=False),replace(OBS,foreground_hwnd=321)]:
            a=self.make(); self.assertFalse(a.begin(ST,SHIP,o,TAIL,10))
    def test_flags(self):
        for f in [0, MAIN_SHIP|1, MAIN_SHIP|(1<<4),MAIN_SHIP|(1<<17),MAIN_SHIP|(1<<30)]:
            a=self.make(); self.assertFalse(a.begin(dict(ST,Flags=f),SHIP,OBS,TAIL,10)); self.assertEqual(a.gate.reason,"invalid_ship_flags")
    def test_wrong_address(self):
        a=self.make(); self.assertFalse(a.begin(dict(ST,Destination_System=999),SHIP,OBS,TAIL,10)); self.assertEqual(a.gate.reason,"wrong_system_or_flight_state")
    def test_cursor_rotation_gap(self):
        for c,r in [(Cursor("new",11),"journal_rotated"),(Cursor(TAIL.generation,13),"journal_sequence_gap")]:
            a=self.make(); self.start(a); a.accept_event(c,event("DockingRequested"),11,True); self.assertEqual(a.gate.reason,r)
    def test_stale_duplicate_events(self):
        a=self.make(); self.start(a); a.accept_event(TAIL,event("DockingGranted",LandingPad=32),11,True); self.assertEqual(a.gate.state,State.REQUESTED)
        a.accept_event(Cursor(TAIL.generation,11),event("DockingRequested"),11,True)
        a.accept_event(Cursor(TAIL.generation,11),event("DockingRequested"),11,True)
        a.accept_event(Cursor(TAIL.generation,12),event("DockingGranted",LandingPad=32),11,True); self.assertEqual(a.gate.state,State.GRANTED)
    def test_timeout_and_focus(self):
        a=self.make(); self.start(a); a.tick(22,True); self.assertEqual(a.gate.reason,"grant_timeout")
        a=self.make(); self.start(a); a.tick(11,False); self.assertEqual(a.gate.reason,"foreground_lost")
    def test_backward_time(self):
        a=self.make(); self.start(a); a.tick(9,True); self.assertEqual(a.gate.reason,"invalid_monotonic_clock")

if __name__ == "__main__": unittest.main()
