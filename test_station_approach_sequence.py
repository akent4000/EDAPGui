import unittest
from dataclasses import replace
from station_approach_sequence import StationApproach,ApproachTarget,FlightObservation,Phase,MAIN_SHIP,SC,SCA,GLIDE
from docking_evidence_adapter import Cursor,LocaleEvidence,PanelObservation

T=ApproachTarget("Pegasi Sector ID-G a12-3",58129697753944,"Havilland's Inheritance",4262249475)
LOCALE=LocaleEvidence("en","Request Docking",True)
GEN="Journal.20261227"; TAIL=Cursor(GEN,100)

def obs(t=0,sc=True,sca=True,focus=0,**kw):
    status={"Flags":MAIN_SHIP|(SC if sc else 0),"Flags2":SCA if sca else 0,
            "Destination_System":T.address,"Destination_Name":T.station,"GuiFocus":focus}
    ship={"cur_star_system":T.system,"status":"in_supercruise" if sc else "in_space",
          "has_supercruise_assist":True,"has_adv_dock_comp":True}
    return FlightObservation(status,ship,t,True)

def drop(**kw):
    return dict({"event":"SupercruiseDestinationDrop","Type":T.station,"MarketID":T.market_id,"Threat":0},**kw)

def exit(**kw):
    return dict({"event":"SupercruiseExit","StarSystem":T.system,"SystemAddress":T.address,"Body":T.station,
                 "BodyType":"Station","Taxi":False,"Multicrew":False},**kw)

def panel(t=4,d="7.4 km"):
    return PanelObservation(["Contacts"],[T.station],["Request Docking"],[d],T.station,t,t,t,True,True,True,123,123,0.2,t)

class TestSequence(unittest.TestCase):
    def make(self,target=T): return StationApproach(target,LOCALE)
    def start(self,a): self.assertTrue(a.begin(obs(),TAIL,0))
    def arrival(self,a):
        self.start(a); a.event(Cursor(GEN,101),drop(),1); a.event(Cursor(GEN,102),exit(),2)
        a.observe(obs(3,False,False),3); self.assertEqual(a.phase,Phase.WAIT_DOCK_EVIDENCE)
    def test_real_route_fixture(self):
        a=self.make(); self.arrival(a)
        self.assertTrue(a.begin_docking(obs(4,False,False,2),panel(),Cursor(GEN,102),4))
        self.assertFalse(a.begin_docking(obs(4,False,False,2),panel(),Cursor(GEN,102),4))
        for seq,event,t in [(103,{"event":"DockingRequested"},5),(104,{"event":"DockingGranted","LandingPad":32},5),(105,{"event":"Docked","StarSystem":T.system},120)]:
            a.event(Cursor(GEN,seq),dict(event,StationName=T.station,MarketID=T.market_id),t)
        self.assertEqual(a.phase,Phase.COMPLETE)
    def test_unknown_market_learned_from_drop(self):
        a=self.make(replace(T,market_id=None)); self.arrival(a); self.assertEqual(a.drop_market_id,T.market_id)
    def test_sca_confirmation(self):
        a=self.make(); self.assertTrue(a.begin(obs(sca=False),TAIL,0)); self.assertEqual(a.phase,Phase.WAIT_SCA)
        a.observe(obs(1),1); self.assertEqual(a.phase,Phase.WAIT_DROP)
    def test_sca_timeout(self):
        a=self.make(); a.begin(obs(sca=False),TAIL,0); a.observe(obs(30,sca=False),30); self.assertEqual(a.reason,"wait_sca_timeout")
    def test_wrong_target(self):
        a=self.make(); o=obs(); o.status["Destination_Name"]="Witt Town"; self.assertFalse(a.begin(o,TAIL,0)); self.assertEqual(a.reason,"wrong_selected_target")
    def test_no_sca(self):
        a=self.make(); o=obs(); o.ship["has_supercruise_assist"]=False; self.assertFalse(a.begin(o,TAIL,0)); self.assertEqual(a.reason,"native_sca_not_installed")
    def test_drop_mismatch(self):
        for event in (drop(MarketID=10),drop(Type="Witt Town"),drop(Threat=1),drop(MarketID=None)):
            a=self.make(); self.start(a); a.event(Cursor(GEN,101),event,1); self.assertEqual(a.reason,"wrong_destination_drop")
    def test_exit_mismatch(self):
        for event in (exit(SystemAddress=1),exit(BodyType="Planet"),exit(Body="Witt Town"),exit(Taxi=True),exit(StarSystem="Anandini")):
            a=self.make(); self.start(a); a.event(Cursor(GEN,101),drop(),1); a.event(Cursor(GEN,102),event,2); self.assertEqual(a.reason,"wrong_supercruise_exit")
    def test_exit_no_drop(self):
        a=self.make(); self.start(a); a.event(Cursor(GEN,101),exit(),1); self.assertEqual(a.reason,"exit_without_verified_drop")
    def test_lost_sca_grace(self):
        a=self.make(); self.start(a); a.observe(obs(1,False,False),1); self.assertEqual(a.phase,Phase.WAIT_DROP)
        a.event(Cursor(GEN,101),drop(),2); a.event(Cursor(GEN,102),exit(),3); a.observe(obs(4,False,False),4); self.assertEqual(a.phase,Phase.WAIT_DOCK_EVIDENCE)
    def test_lost_sca_no_drop(self):
        a=self.make(); self.start(a); a.observe(obs(1,False,False),1); a.observe(obs(16,False,False),16); self.assertEqual(a.reason,"sca_lost_without_drop")
    def test_no_dock_computer(self):
        a=self.make(); self.start(a); a.event(Cursor(GEN,101),drop(),1); a.event(Cursor(GEN,102),exit(),2); o=obs(3,False,False); o.ship["has_adv_dock_comp"]=False; a.observe(o,3); self.assertEqual(a.reason,"native_docking_computer_not_confirmed")
    def test_stale_status(self):
        a=self.make(); self.start(a); a.observe(obs(),3); self.assertEqual(a.reason,"stale_status")
    def test_cursor_gaps_and_rotation(self):
        for cursor,reason in [(Cursor(GEN,102),"journal_sequence_gap"),(Cursor("other",101),"journal_rotated")]:
            a=self.make(); self.start(a); a.event(cursor,drop(),1); self.assertEqual(a.reason,reason)
    def test_interdiction_and_focus(self):
        a=self.make(); self.start(a); a.event(Cursor(GEN,101),{"event":"Interdicted"},1); self.assertEqual(a.reason,"unexpected_Interdicted")
        a=self.make(); self.start(a); a.observe(replace(obs(1),foreground=False),1); self.assertEqual(a.reason,"foreground_lost")
    def test_dock_distance_unknown_or_far(self):
        for distance in ["8 km","unknown"]:
            a=self.make(); self.arrival(a); self.assertFalse(a.begin_docking(obs(4,False,False,2),panel(d=distance),Cursor(GEN,102),4)); self.assertEqual(a.phase,Phase.FAILED)
    def test_dock_requires_tail(self):
        a=self.make(); self.arrival(a); self.assertFalse(a.begin_docking(obs(4,False,False,2),panel(),Cursor(GEN,103),4)); self.assertEqual(a.reason,"unread_journal_before_docking")
    def test_approach_and_exit_timeouts(self):
        a=self.make(); self.start(a); a.observe(obs(900),900); self.assertEqual(a.reason,"wait_drop_timeout")
        a=self.make(); self.start(a); a.event(Cursor(GEN,101),drop(),1); a.observe(obs(16),16); self.assertEqual(a.reason,"wait_exit_timeout")

if __name__=="__main__": unittest.main()
